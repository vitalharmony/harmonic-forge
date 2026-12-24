#!/usr/bin/env python3
"""check_lane3_ready.py's readiness logic."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import re
import unittest
from pathlib import Path
from unittest import mock

SPEC = importlib.util.spec_from_file_location(
    "check_lane3_ready", Path(__file__).parent / "check_lane3_ready.py"
)
c = importlib.util.module_from_spec(SPEC)
sys.modules["check_lane3_ready"] = c
SPEC.loader.exec_module(c)


DEFAULT_SHA = "a" * 40


_MARKER_TMP: tempfile.TemporaryDirectory | None = None
_MARKER_PATCH = None


def setUpModule() -> None:
    """harmonic-forge#1117 post-verdict finding: `main(["--mark-active"])` now clears
    the marker itself, so a test that reaches it must never touch the real
    LANE3_ACTIVE of the checkout running the suite. Every test in this module gets
    a throwaway marker path; a test that needs its own patches `_marker` again."""
    global _MARKER_TMP, _MARKER_PATCH
    _MARKER_TMP = tempfile.TemporaryDirectory()
    _MARKER_PATCH = mock.patch.object(c, "_marker",
                                      return_value=Path(_MARKER_TMP.name) / "LANE3_ACTIVE")
    _MARKER_PATCH.start()


def tearDownModule() -> None:
    _MARKER_PATCH.stop()
    _MARKER_TMP.cleanup()


def _comment(
    comment_id: int,
    kind: str | None,
    created_at: str,
    sha: str = DEFAULT_SHA,
    tier: str | None = "W",
    body_sha256: str | None = None,
    updated_at: str | None = None,
) -> dict:
    """`tier` only matters for `kind="sweep"` -- defaults to "W"
    (any non-R tier) so every pre-existing call site keeps requiring an AE
    exactly as before, unmodified. Pass `tier=None` for a sweep that
    declares no tier at all (AC4); pass an explicit `tier="R"`/`"P"`/etc.
    for the new tier-R and ceiling-resolution cases. `body_sha256`, when
    given, is embedded in the footer for AC6's tamper-detection cases --
    omitted (the common case) means no body-sha256 marker at all, which
    `verify_body_sha256()` treats as "nothing to verify," not a mismatch."""
    if not kind:
        return {
            "id": comment_id, "body": "plain discussion", "created_at": created_at,
            "updated_at": updated_at or created_at,
            "html_url": f"https://github.com/vitalharmony/hrse/issues/1#issuecomment-{comment_id}",
        }
    prefix = f"Write tier {tier} throughout.\n\n" if kind == "sweep" and tier else ""
    body_sha256_field = f"; body-sha256={body_sha256}" if body_sha256 else ""
    body = f"{prefix}body text\n\n<!-- l1-post v1; kind={kind}; sha={sha}{body_sha256_field} -->"
    return {
        "id": comment_id,
        "body": body,
        "created_at": created_at,
        "updated_at": updated_at or created_at,
        "html_url": f"https://github.com/vitalharmony/hrse/issues/1#issuecomment-{comment_id}",
    }


def _gate(comment_id: int, verdict: str, sha: str | None, *, poster: str = "LANE3",
          digest: bool = True, edited: bool = False, updated_at: str | None = None) -> dict:
    """harmonic-forge#1694: a Lane 3 gate report as `post_lane_discussion.py`
    posts it -- footer `kind=gate-result; posted-by=<poster>; body-sha256=` over
    the text above. `sha=None` names no gated SHA; `edited` changes the body
    after the digest was taken."""
    import hashlib  # noqa: PLC0415
    head_sha = f"Head-SHA: `{sha}`\n" if sha else ""
    prefix = (f"## Lane 3 Gate Results \u2014 {verdict}\n\n**Verdict:** {verdict}\n"
              f"{head_sha}CI: green\n\nTCs ran.")
    field = f" body-sha256={hashlib.sha256(prefix.encode()).hexdigest()};" if digest else ""
    body = f"{prefix}\n\n<!-- l1-post v1; kind=gate-result; posted-by={poster};{field} -->\n"
    if edited:
        body = body.replace("TCs ran.", "TCs ran twice.")
    return {"id": comment_id, "body": body, "created_at": "2026-08-15T10:30:00Z",
            "updated_at": updated_at or "2026-08-15T10:30:00Z",
            "html_url": f"https://github.com/vitalharmony/hrse/issues/1#issuecomment-{comment_id}"}


def decoy_retest(sha: str, gate_id: int) -> str:
    """harmonic-forge#1694 mechanism C: an `l1-post --kind retest` body with
    its own digest-valid footer, then an indented `kind=discussion` decoy
    footer whose digest covers everything above it (so the raw last footer
    verifies, and `verify_body_sha256` passes)."""
    import hashlib  # noqa: PLC0415
    prefix = "## Retest\n\n**Finding:** TC3\n**Ruling:** Retest\n**Next:** re-test"
    own = (f"<!-- l1-post v1; kind=retest; sha={sha}; gate-result={gate_id}; "
           f"body-sha256={hashlib.sha256(prefix.encode()).hexdigest()} -->")
    head = f"{prefix}\n\n{own}\n\n    "
    decoy_digest = hashlib.sha256(head.rstrip("\n").encode()).hexdigest()
    return f"{head}<!-- l1-post v1; kind=discussion; body-sha256={decoy_digest} -->"


class LatestByKindTests(unittest.TestCase):
    def test_finds_most_recent_matching_kind(self):
        comments = [
            _comment(1, "ae", "2026-08-15T10:00:00Z"),
            _comment(2, "sweep", "2026-08-15T09:00:00Z"),
            _comment(3, "ae", "2026-08-15T11:00:00Z"),
        ]
        latest = c.latest_by_kind(comments, "ae")
        self.assertEqual(latest["id"], 3)

    def test_ignores_unmarked_and_other_kinds(self):
        comments = [_comment(1, None, "2026-08-15T10:00:00Z"), _comment(2, "handoff", "2026-08-15T10:01:00Z")]
        self.assertIsNone(c.latest_by_kind(comments, "ae"))

    def test_no_match_returns_none(self):
        self.assertIsNone(c.latest_by_kind([], "sweep"))


class IssueForBranchTests(unittest.TestCase):
    def test_picks_most_recent_receipt_for_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "1-100.json").write_text(json.dumps(
                {"branch": "fix/1-x", "issue": 1, "created_at": "2026-08-15T09:00:00Z"}))
            (root / "2-200.json").write_text(json.dumps(
                {"branch": "fix/2-y", "issue": 2, "created_at": "2026-08-15T09:00:00Z"}))
            (root / "1-101.json").write_text(json.dumps(
                {"branch": "fix/1-x", "issue": 1, "created_at": "2026-08-15T10:00:00Z"}))
            with mock.patch.object(c, "RECEIPT_ROOT", root):
                self.assertEqual(c.issue_for_branch("fix/1-x"), 1)

    def test_no_matching_receipt_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "1-100.json").write_text(json.dumps(
                {"branch": "fix/1-x", "issue": 1, "created_at": "2026-08-15T09:00:00Z"}))
            with mock.patch.object(c, "RECEIPT_ROOT", root):
                with self.assertRaises(SystemExit):
                    c.issue_for_branch("fix/999-nope")

    def test_no_receipt_root_fails(self):
        with mock.patch.object(c, "RECEIPT_ROOT", Path("/nonexistent/does/not/exist")):
            with self.assertRaises(SystemExit):
                c.issue_for_branch("fix/1-x")


class MarkActiveTests(unittest.TestCase):
    """harmonic-forge#1117 preclose survivor: `mise run lane3-begin -- --help`
    used to exit 0 through an EXIT trap that then wrote LANE3_ACTIVE with no
    check run. The check owns the marker now and writes it only on a pass."""

    def _main(self, comments, argv):
        # harmonic-forge#1291 (REFORGE): --mark-active now requires its precheck
        # receipt first; these tests are about the marker, so the receipt passes.
        import _preflight  # noqa: PLC0415
        with mock.patch.object(_preflight, "require", return_value=None), \
             mock.patch.object(c, "current_branch", return_value="fix/1-x"), \
             mock.patch.object(c, "current_repo", return_value="vitalharmony/hrse"), \
             mock.patch.object(c, "issue_for_branch", return_value=1), \
             mock.patch.object(c, "fetch_comments", return_value=comments), \
             mock.patch.object(c, "current_head_sha", return_value=DEFAULT_SHA), \
             mock.patch.object(c, "mark_active") as mark:
            try:
                c.main(argv)
            except SystemExit:
                pass
        return mark

    def test_pass_marks(self):
        mark = self._main([_comment(1, "ae", "2026-08-15T09:00:00Z"),
                           _comment(2, "sweep", "2026-08-15T10:00:00Z")], ["--mark-active"])
        mark.assert_called_once_with()

    def test_refusal_and_help_do_not_mark(self):
        mark = self._main([_comment(1, "sweep", "2026-08-15T10:00:00Z")], ["--mark-active"])
        mark.assert_not_called()
        mark = self._main([], ["--mark-active", "--help"])
        mark.assert_not_called()

    def test_real_help_writes_no_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q", tmp], check=True)
            done = subprocess.run([sys.executable, str(Path(c.__file__)), "--mark-active", "--help"],
                                  cwd=tmp, capture_output=True, text=True, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertFalse((Path(tmp) / ".git" / "LANE3_ACTIVE").exists())

    def test_refusal_clears_a_stale_marker(self):
        # harmonic-forge#792: a marker an earlier gate left never survives a refusal.
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "LANE3_ACTIVE"
            marker.touch()
            with mock.patch.object(c, "_marker", return_value=marker):
                self._main([_comment(1, "sweep", "2026-08-15T10:00:00Z")], ["--mark-active"])
            self.assertFalse(marker.exists())

    @unittest.skipUnless(shutil.which("mise"), "mise not installed")
    def test_lane3_begin_help_keeps_a_live_marker(self):
        # harmonic-forge#1117 pass-2 survivor: the task body used to `rm -f`
        # the marker before the script parsed `-- --help`, so reading the
        # flags mid-gate unlocked nothing and deleted the live marker.
        repo = Path(c.__file__).resolve().parents[2]
        text = (repo / "mise.toml").read_text()
        start = re.search(r"(?m)^\[tasks\.lane3-begin\]\n", text)
        end = re.search(r"(?m)^\[[A-Za-z]", text[start.end():])
        block = text[start.start(): start.end() + end.start()]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", tmp], check=True)
            (root / "tools").mkdir()
            (root / "tools" / "gh").symlink_to(Path(c.__file__).resolve().parent)
            (root / "mise.toml").write_text(block)
            marker = root / ".git" / "LANE3_ACTIVE"
            marker.touch()
            env = {**os.environ, "MISE_TRUSTED_CONFIG_PATHS": tmp}
            done = subprocess.run(["mise", "run", "-q", "lane3-begin", "--", "--help"],
                                  cwd=tmp, env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertTrue(marker.exists(), "lane3-begin -- --help deleted a live marker")


class MarkActiveOwnerTests(unittest.TestCase):
    """harmonic-forge#1689: the marker names its owner, so forge_onboard's
    advance guard (hrse#1757) can see a live gate."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.git_dir = Path(self.tmp.name)
        self.marker = self.git_dir / "LANE3_ACTIVE"
        patch = mock.patch.object(c, "_marker", return_value=self.marker)
        patch.start()
        self.addCleanup(patch.stop)

    def _fields(self) -> dict[str, str]:
        return dict(line.split("=", 1) for line in self.marker.read_text().splitlines())

    def test_ac1_marker_carries_only_writer_generated_values(self):
        """harmonic-forge#1689 REFORGE: exactly owner_pid and started_at; no
        path or environment-derived value reaches the file."""
        c.mark_active(owner=4242)
        text = self.marker.read_text()
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(len(text.splitlines()), 2)
        fields = self._fields()
        self.assertEqual(list(fields), ["owner_pid", "started_at"])
        self.assertEqual(fields["owner_pid"], "4242")
        from datetime import datetime  # noqa: PLC0415
        self.assertIsNotNone(datetime.fromisoformat(fields["started_at"]).tzinfo)
        self.assertEqual([p.name for p in self.git_dir.iterdir()], ["LANE3_ACTIVE"])

    def test_ac1_default_owner_is_lane3_marker_session_owner(self):
        sys.path.insert(0, str(Path(c.__file__).resolve().parents[1] / "lane"))
        import lane3_marker  # noqa: PLC0415
        with mock.patch.object(lane3_marker, "session_owner", return_value=31337) as owner:
            c.mark_active()
        owner.assert_called_once_with()
        self.assertEqual(self._fields()["owner_pid"], "31337")

    def test_ac2_no_owner_refuses_and_writes_nothing(self):
        for missing in (None, 0):
            with self.subTest(owner=missing), \
                 mock.patch.object(c, "_session_owner", return_value=missing), \
                 mock.patch("sys.stderr", new_callable=__import__("io").StringIO) as err:
                with self.assertRaises(SystemExit) as raised:
                    c.mark_active()
                self.assertNotEqual(raised.exception.code, 0)
                self.assertIn("could not resolve this session's owner pid", err.getvalue())
                self.assertEqual(list(self.git_dir.iterdir()), [])

    def test_ac2_readiness_refusal_writes_nothing(self):
        # harmonic-forge#1117 preserved: mark_active itself (not a mock) is
        # never reached when the readiness check refuses.
        import _preflight  # noqa: PLC0415
        with mock.patch.object(_preflight, "require", return_value=None), \
             mock.patch.object(c, "_session_owner", return_value=4242), \
             mock.patch.object(c, "current_repo", return_value="vitalharmony/hrse"), \
             mock.patch.object(c, "issue_for_branch", return_value=1), \
             mock.patch.object(c, "current_branch", return_value="fix/1-x"), \
             mock.patch.object(c, "fetch_comments",
                               return_value=[_comment(1, "sweep", "2026-08-15T10:00:00Z")]), \
             mock.patch.object(c, "current_head_sha", return_value=DEFAULT_SHA):
            with self.assertRaises(SystemExit):
                c.main(["--mark-active"])
        self.assertEqual(list(self.git_dir.iterdir()), [])

    def test_ac1_failed_rename_leaves_no_temp_file(self):
        with mock.patch.object(c.os, "replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                c.mark_active(owner=4242)
        self.assertEqual(list(self.git_dir.iterdir()), [])

    def test_p1r_the_temp_file_is_made_in_the_git_dir(self):
        """reforge pass-1 survivor: os.replace is atomic only within one
        filesystem, and every test git dir shares the default temp dir's
        device, so the rename's source path is what proves the location."""
        real = c.os.replace
        seen = []

        def record(src, dst):
            seen.append((Path(src), Path(dst)))
            return real(src, dst)

        with mock.patch.object(c.os, "replace", side_effect=record):
            c.mark_active(owner=4242)
        self.assertEqual(len(seen), 1)
        src, dst = seen[0]
        self.assertEqual(dst, self.marker)
        self.assertEqual(src.parent, self.marker.parent)
        self.assertTrue(src.name.startswith(".LANE3_ACTIVE."), src.name)

    def test_p2r_a_sigterm_between_write_and_rename_leaves_no_temp_file(self):
        """Reforge pass-2 survivor (sticky-wicket PATCH): a SIGTERM that arrives
        after the temp write and before the rename is held until the rename is
        done, so the process dies with the marker published and no temp file."""
        script = (
            "import os, signal, sys\n"
            "from pathlib import Path\n"
            "from unittest import mock\n"
            "import importlib.util\n"
            f"spec = importlib.util.spec_from_file_location('c', {str(Path(c.__file__))!r})\n"
            "c = importlib.util.module_from_spec(spec); sys.modules['c'] = c\n"
            "spec.loader.exec_module(c)\n"
            "marker = Path(sys.argv[1]) / 'LANE3_ACTIVE'\n"
            "real = os.replace\n"
            "def term_then_replace(src, dst):\n"
            "    os.kill(os.getpid(), signal.SIGTERM)\n"
            "    return real(src, dst)\n"
            "with mock.patch.object(c, '_marker', return_value=marker), \\\n"
            "     mock.patch.object(c.os, 'replace', side_effect=term_then_replace):\n"
            "    c.mark_active(owner=4242)\n"
            "print('survived the signal')\n")
        proc = subprocess.run([sys.executable, "-B", "-c", script, str(self.git_dir)],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, -15, proc.stderr)
        self.assertNotIn("survived the signal", proc.stdout)
        self.assertEqual([p.name for p in self.git_dir.iterdir()], ["LANE3_ACTIVE"])
        self.assertEqual(self._fields()["owner_pid"], "4242")

    def test_ac1_rename_replaces_an_existing_marker(self):
        self.marker.write_text("stale\n")
        c.mark_active(owner=4242)
        self.assertEqual(self._fields()["owner_pid"], "4242")


class MainReadinessTests(unittest.TestCase):
    """End-to-end main() against mocked branch/repo/comments -- the actual
    refusal logic this check exists to add."""

    def _run_main(self, comments: list[dict], argv: list[str] | None = None, head_sha: str = DEFAULT_SHA) -> None:
        with mock.patch.object(c, "current_branch", return_value="fix/1-x"), \
             mock.patch.object(c, "current_repo", return_value="vitalharmony/hrse"), \
             mock.patch.object(c, "issue_for_branch", return_value=1), \
             mock.patch.object(c, "fetch_comments", return_value=comments), \
             mock.patch.object(c, "current_head_sha", return_value=head_sha):
            c.main(argv if argv is not None else [])

    def test_refuses_with_no_ae(self):
        with self.assertRaises(SystemExit):
            self._run_main([_comment(1, "sweep", "2026-08-15T10:00:00Z")])

    def test_refuses_with_ae_but_no_sweep(self):
        with self.assertRaises(SystemExit):
            self._run_main([_comment(1, "ae", "2026-08-15T10:00:00Z")])

    def test_refuses_with_sweep_before_ae(self):
        """AE was re-triggered (e.g. rescoped spec) without a fresh sweep."""
        with self.assertRaises(SystemExit):
            self._run_main([
                _comment(1, "sweep", "2026-08-15T09:00:00Z"),
                _comment(2, "ae", "2026-08-15T10:00:00Z"),
            ])

    def test_passes_with_ae_then_sweep(self):
        self._run_main([
            _comment(1, "ae", "2026-08-15T09:00:00Z"),
            _comment(2, "sweep", "2026-08-15T10:00:00Z"),
        ])

    def test_passes_with_ae_then_sweep_in_the_same_wall_clock_second(self):
        """harmonic-forge#381: the atomic ae-and-sweep path can post both
        comments inside one GitHub REST created_at second (one-second
        resolution). The ordering must still be decided by comment id
        (strictly monotonic), not by a created_at value that can tie."""
        self._run_main([
            _comment(1, "ae", "2026-08-15T09:00:00Z"),
            _comment(2, "sweep", "2026-08-15T09:00:00Z"),
        ])

    def test_refuses_with_sweep_before_ae_in_the_same_wall_clock_second(self):
        """The id-based comparison must still correctly REJECT a same-second
        sweep-then-ae -- confirms the fix didn't just make same-second pairs
        always pass regardless of true order. Sweep's id (1) is lower than
        AE's (2), i.e. the sweep was actually posted first."""
        with self.assertRaises(SystemExit):
            self._run_main([
                _comment(1, "sweep", "2026-08-15T09:00:00Z"),
                _comment(2, "ae", "2026-08-15T09:00:00Z"),
            ])


class ExplicitIssueFlagTests(unittest.TestCase):
    """--issue bypasses branch-derived resolution entirely, so a
    worktree on a stale/unrelated branch (a prior gate's) or already
    detached can still validate the intended issue."""

    def test_explicit_issue_skips_branch_derivation_entirely(self):
        comments = [
            _comment(1, "ae", "2026-08-15T09:00:00Z"),
            _comment(2, "sweep", "2026-08-15T10:00:00Z"),
        ]
        with mock.patch.object(c, "current_branch") as branch, \
             mock.patch.object(c, "current_repo", return_value="vitalharmony/hrse"), \
             mock.patch.object(c, "issue_for_branch") as issue_for_branch, \
             mock.patch.object(c, "fetch_comments", return_value=comments) as fetch, \
             mock.patch.object(c, "current_head_sha", return_value=DEFAULT_SHA):
            c.main(["--issue", "1145"])
        branch.assert_not_called()
        issue_for_branch.assert_not_called()
        fetch.assert_called_once_with("vitalharmony/hrse", 1145)

    def test_explicit_issue_works_from_a_detached_head(self):
        """The exact failure mode: current_branch() would raise
        SystemExit on a detached HEAD, but --issue never calls it."""
        comments = [
            _comment(1, "ae", "2026-08-15T09:00:00Z"),
            _comment(2, "sweep", "2026-08-15T10:00:00Z"),
        ]
        with mock.patch.object(c, "current_branch", side_effect=SystemExit(1)), \
             mock.patch.object(c, "current_repo", return_value="vitalharmony/hrse"), \
             mock.patch.object(c, "fetch_comments", return_value=comments), \
             mock.patch.object(c, "current_head_sha", return_value=DEFAULT_SHA):
            c.main(["--issue", "1145"])  # must not raise

    def test_no_issue_flag_still_derives_from_branch(self):
        """Regression guard: the default (no --issue) path is unchanged."""
        comments = [
            _comment(1, "ae", "2026-08-15T09:00:00Z"),
            _comment(2, "sweep", "2026-08-15T10:00:00Z"),
        ]
        with mock.patch.object(c, "current_branch", return_value="fix/1-x"), \
             mock.patch.object(c, "current_repo", return_value="vitalharmony/hrse"), \
             mock.patch.object(c, "issue_for_branch", return_value=1) as issue_for_branch, \
             mock.patch.object(c, "fetch_comments", return_value=comments), \
             mock.patch.object(c, "current_head_sha", return_value=DEFAULT_SHA):
            c.main([])
        issue_for_branch.assert_called_once_with("fix/1-x")


class ShimLoadImportsSiblingsTests(unittest.TestCase):
    """harmonic-forge#869: HRSE2 loads this file with `runpy.run_path`
    from its own `scripts/`, so `tools/gh` is never on `sys.path` there.
    Replays that load in a clean subprocess and reaches carry_forward's
    function-level `import _standing_grant`, which crashed every
    `lane3-begin` on 766a264."""

    def test_runpy_load_from_foreign_dir_reaches_carry_forward(self) -> None:
        import subprocess
        here = Path(__file__).resolve().parent
        canonical = here / "check_lane3_ready.py"
        with tempfile.TemporaryDirectory() as foreign:
            # A consumer `scripts/` dir carrying a same-named shim, first on
            # sys.path exactly as HRSE2's shim leaves it.
            (Path(foreign) / "check_lane3_ready.py").write_text(
                "raise SystemExit('shim shadowed the canonical module')\n"
            )
            script = (
                "import runpy, sys\n"
                f"sys.path = [{foreign!r}] + [p for p in sys.path"
                f" if p not in ({str(here)!r}, '')]\n"
                f"g = runpy.run_path({str(canonical)!r}, run_name='_shim_load')\n"
                "print(g['carry_forward']([], {'id': 1, 'body': ''}, 'a' * 40))\n"
                "print(sys.modules['check_lane3_ready'].__file__)\n"
            )
            result = subprocess.run(
                [sys.executable, "-I", "-c", script], cwd=foreign,
                capture_output=True, text=True, timeout=60,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("ModuleNotFoundError", result.stderr)
        verdict, clr_file = result.stdout.strip().splitlines()
        self.assertEqual(verdict, "None")
        self.assertEqual(Path(clr_file).resolve(), canonical)


class ShaCarryForwardTests(unittest.TestCase):
    """The AE's own sha= marker must actually authorize the
    checked-out commit, not just exist. Fixtures replay two real issues'
    recorded shapes -- both a pre-fix AE followed by a re-push with no
    fresh authorization at all."""

    NEW_SHA = "2" * 40

    def _run_main(self, comments: list[dict]) -> None:
        with mock.patch.object(c, "current_branch", return_value="fix/1-x"), \
             mock.patch.object(c, "current_repo", return_value="vitalharmony/hrse"), \
             mock.patch.object(c, "issue_for_branch", return_value=1), \
             mock.patch.object(c, "fetch_comments", return_value=comments), \
             mock.patch.object(c, "current_head_sha", return_value=self.NEW_SHA):
            c.main([])

    def test_matching_sha_passes_as_today(self):
        self._run_main([
            _comment(1, "ae", "2026-08-15T09:00:00Z", sha=self.NEW_SHA),
            _comment(2, "sweep", "2026-08-15T10:00:00Z", sha=self.NEW_SHA),
        ])

    def test_mismatched_sha_with_no_carry_forward_fails(self):
        """Those issues' shape before Lane 3 flagged the gap: a fix-and-
        repush cycle with only the pre-fix AE on record, no ready-for-l3
        naming the new commit."""
        with self.assertRaises(SystemExit):
            self._run_main([
                _comment(1, "ae", "2026-08-15T09:00:00Z", sha=DEFAULT_SHA),
                _comment(2, "sweep", "2026-08-15T10:00:00Z", sha=DEFAULT_SHA),
            ])

    def test_mismatched_sha_with_postdating_ready_for_l3_passes(self):
        """The carry-forward path: a Lane 1 ready-for-l3 posted after the AE,
        naming the actual checked-out commit, extends the AE's authorization
        without requiring a fresh AE for the routine repush cycle.
        harmonic-forge#1694: R-0209's cycle, so the FAIL that cycle had (a
        Lane 3 report on the AE's SHA) sits between the AE and the carry."""
        self._run_main([
            _comment(1, "ae", "2026-08-15T09:00:00Z", sha=DEFAULT_SHA),
            _comment(2, "sweep", "2026-08-15T10:00:00Z", sha=DEFAULT_SHA),
            _gate(3, "FAIL", DEFAULT_SHA),
            _comment(4, "ready-for-l3", "2026-08-15T11:00:00Z", sha=self.NEW_SHA),
        ])

    def test_ready_for_l3_predating_ae_does_not_count_as_carry_forward(self):
        """Only a ready-for-l3 that POSTDATES the AE counts -- one from
        before the AE was even posted proves nothing about this commit."""
        with self.assertRaises(SystemExit):
            self._run_main([
                _comment(1, "ready-for-l3", "2026-08-15T08:00:00Z", sha=self.NEW_SHA),
                _comment(2, "ae", "2026-08-15T09:00:00Z", sha=DEFAULT_SHA),
                _comment(3, "sweep", "2026-08-15T10:00:00Z", sha=DEFAULT_SHA),
            ])

    def test_ready_for_l3_naming_a_different_sha_does_not_count(self):
        """A postdating ready-for-l3 that names yet a THIRD sha (neither the
        AE's nor HEAD's) is not a valid carry-forward for this commit."""
        with self.assertRaises(SystemExit):
            self._run_main([
                _comment(1, "ae", "2026-08-15T09:00:00Z", sha=DEFAULT_SHA),
                _comment(2, "sweep", "2026-08-15T10:00:00Z", sha=DEFAULT_SHA),
                _comment(3, "ready-for-l3", "2026-08-15T11:00:00Z", sha="3" * 40),
            ])

    def test_ae_with_no_parseable_sha_fails(self):
        """An AE footer that is missing its sha= marker entirely -- must fail
        closed, not treat "no sha" as "any commit is fine"."""
        with self.assertRaises(SystemExit):
            self._run_main([
                {"id": 1, "body": "## AE\nApproved.\n\n<!-- l1-post v1; kind=ae; body-sha256=x -->",
                 "created_at": "2026-08-15T09:00:00Z", "updated_at": "2026-08-15T09:00:00Z",
                 "html_url": "https://github.com/vitalharmony/hrse/issues/1#issuecomment-1"},
                _comment(2, "sweep", "2026-08-15T10:00:00Z", sha=DEFAULT_SHA),
            ])


class WriteTierParsingTests(unittest.TestCase):
    """Ceiling resolution, not first-match."""

    def test_ceiling_not_first_match(self):
        """The literal bug Lane 1's pitch-inspection caught live: a naive
        first-match regex resolves "R" here and skips the AE requirement --
        must resolve to P instead."""
        body = (
            "Write tier R throughout.\n\n"
            "### Test cases\n"
            "- TC7 -- if this needs escalation, write tier P is required.\n"
        )
        self.assertEqual(c.parse_write_tier(body), "P")

    def test_single_tier_resolves_to_itself(self):
        self.assertEqual(c.parse_write_tier("Write tier R throughout."), "R")

    def test_no_tier_mention_returns_none(self):
        self.assertIsNone(c.parse_write_tier("No tier declaration here."))

    def test_real_hrse1324_sweep_text_resolves_to_r(self):
        """Replay a live precedent's actual wording, not a
        paraphrase."""
        body = (
            "**All eleven cases are read-only.** Write tier R throughout -- "
            "**no AE is issued and none is needed.**"
        )
        self.assertEqual(c.parse_write_tier(body), "R")

    def test_real_harmonic_forge401_sweep_text_resolves_to_r(self):
        body = "**All eight cases are read-only.** Write tier R throughout -- **no AE is issued and none is needed.**"
        self.assertEqual(c.parse_write_tier(body), "R")


class TierRAuthorityTests(unittest.TestCase):
    """The sweep itself is a valid authorization
    anchor when it declares tier R and no AE exists."""

    NEW_SHA = "2" * 40

    def _run_main(self, comments: list[dict], head_sha: str = DEFAULT_SHA) -> None:
        with mock.patch.object(c, "current_branch", return_value="fix/1-x"), \
             mock.patch.object(c, "current_repo", return_value="vitalharmony/hrse"), \
             mock.patch.object(c, "issue_for_branch", return_value=1), \
             mock.patch.object(c, "fetch_comments", return_value=comments), \
             mock.patch.object(c, "current_head_sha", return_value=head_sha):
            c.main(["--issue", "1145"])

    def test_tier_r_no_ae_matching_sha_passes(self):
        """AC2: the core new path."""
        self._run_main([_comment(1, "sweep", "2026-08-15T10:00:00Z", tier="R")])  # must not raise

    def test_tier_w_no_ae_fails_naming_the_tier(self):
        """AC3/AC5: above tier R still requires an AE; message names the tier."""
        with self.assertRaises(SystemExit):
            self._run_main([_comment(1, "sweep", "2026-08-15T10:00:00Z", tier="W")])

    def test_tier_p_no_ae_fails_naming_the_tier(self):
        with self.assertRaises(SystemExit):
            self._run_main([_comment(1, "sweep", "2026-08-15T10:00:00Z", tier="P")])

    def test_no_tier_declared_fails_distinctly_from_ae_missing(self):
        """AC4: silence must never be read as tier R, and must be a
        different failure than 'no AE' -- both are checked, but a missing
        tier declaration is caught first (it's checked before the AE
        lookup even happens)."""
        with self.assertRaises(SystemExit):
            self._run_main([_comment(1, "sweep", "2026-08-15T10:00:00Z", tier=None)])

    def test_tier_r_stale_sha_no_ready_for_l3_fails(self):
        """AC7: a tier-R sweep whose sha doesn't match HEAD, with nothing
        carrying it forward, is stale and must be rejected -- the
        regression the AE-anchor removal could otherwise introduce."""
        with self.assertRaises(SystemExit):
            self._run_main(
                [_comment(1, "sweep", "2026-08-15T10:00:00Z", sha=DEFAULT_SHA, tier="R")],
                head_sha=self.NEW_SHA,
            )

    def test_tier_r_stale_sha_carried_forward_by_ready_for_l3_passes(self):
        """AC7: the same carry_forward() mechanism the AE path already uses
        for a stale AE, reused for a stale tier-R sweep. harmonic-forge#1694:
        the FAIL of R-0209's cycle, on the sweep's SHA, sits in the window."""
        self._run_main(
            [
                _comment(1, "sweep", "2026-08-15T10:00:00Z", sha=DEFAULT_SHA, tier="R"),
                _gate(2, "FAIL", DEFAULT_SHA),
                _comment(3, "ready-for-l3", "2026-08-15T11:00:00Z", sha=self.NEW_SHA),
            ],
            head_sha=self.NEW_SHA,
        )  # must not raise

    def test_tier_w_with_valid_ae_passes_exactly_as_today(self):
        """AC3 non-regression, exercised through the renamed `authority`
        param: an AE-present path is completely untouched by this issue."""
        self._run_main([
            _comment(1, "ae", "2026-08-15T09:00:00Z"),
            _comment(2, "sweep", "2026-08-15T10:00:00Z", tier="W"),
        ])  # must not raise

    def test_ae_present_governs_even_when_sweep_declares_tier_r(self):
        """An AE, when present, is checked first regardless of tier -- not
        a special carve-out, just 'the AE path runs first' (see main()'s
        structure). A stale/mismatched AE here still fails on ITS own
        terms, it does not silently fall back to the tier-R path."""
        with self.assertRaises(SystemExit):
            self._run_main(
                [
                    _comment(1, "ae", "2026-08-15T09:00:00Z", sha=DEFAULT_SHA),
                    _comment(2, "sweep", "2026-08-15T10:00:00Z", sha=DEFAULT_SHA, tier="R"),
                ],
                head_sha=self.NEW_SHA,
            )


class BodySha256VerificationTests(unittest.TestCase):
    """When the sweep itself is the authorization anchor,
    its fetched body must match its own recorded body-sha256 -- comments
    are editable in place."""

    def _digest_for(self, prefix_body: str) -> str:
        import hashlib
        return hashlib.sha256(prefix_body.rstrip("\n").encode()).hexdigest()

    def test_no_recorded_digest_is_not_a_mismatch(self):
        """Absence of a body-sha256 marker (every pre-#1359 comment, and
        every fixture in this file that doesn't pass body_sha256=) is
        'nothing to verify', not a failure -- that's AC4/no-tier's job,
        not this check's."""
        comment = _comment(1, "sweep", "2026-08-15T10:00:00Z", tier="R")
        self.assertTrue(c.verify_body_sha256(comment))

    def test_matching_digest_verifies(self):
        prefix = "Write tier R throughout.\n\nbody text"
        digest = self._digest_for(prefix)
        comment = _comment(1, "sweep", "2026-08-15T10:00:00Z", tier="R", body_sha256=digest)
        self.assertTrue(c.verify_body_sha256(comment))

    def test_edited_body_fails_verification(self):
        """The actual tamper case: the recorded digest was computed
        against different text than what's fetched now."""
        wrong_digest = self._digest_for("Write tier R throughout.\n\noriginal text")
        comment = _comment(1, "sweep", "2026-08-15T10:00:00Z", tier="R", body_sha256=wrong_digest)
        self.assertFalse(c.verify_body_sha256(comment))

    def test_mismatch_fails_the_full_readiness_check(self):
        """End-to-end: a tier-R gate must not start on an unverifiable
        sweep."""
        wrong_digest = "0" * 64
        comment = _comment(1, "sweep", "2026-08-15T10:00:00Z", tier="R", body_sha256=wrong_digest)
        with mock.patch.object(c, "current_branch", return_value="fix/1-x"), \
             mock.patch.object(c, "current_repo", return_value="vitalharmony/hrse"), \
             mock.patch.object(c, "issue_for_branch", return_value=1), \
             mock.patch.object(c, "fetch_comments", return_value=[comment]), \
             mock.patch.object(c, "current_head_sha", return_value=DEFAULT_SHA):
            with self.assertRaises(SystemExit):
                c.main(["--issue", "1145"])


class EveryTierSweepIntegrityTests(unittest.TestCase):
    """harmonic-forge#861: `resolve_gate_authority` refuses an edited sweep at
    every tier, not only on the tier-R branch where the sweep is the authority."""

    WRONG = "0" * 64

    def test_an_edited_tier_w_sweep_under_an_ae_refuses(self):
        comments = [_comment(1, "ae", "2026-08-15T10:00:00Z"),
                    _comment(2, "sweep", "2026-08-15T10:01:00Z", tier="W", body_sha256=self.WRONG)]
        authority, message = c.resolve_gate_authority(comments, DEFAULT_SHA)
        self.assertIsNone(authority)
        self.assertIn("body-sha256", message)

    def test_an_edited_tier_r_sweep_refuses(self):
        comments = [_comment(2, "sweep", "2026-08-15T10:01:00Z", tier="R", body_sha256=self.WRONG)]
        authority, message = c.resolve_gate_authority(comments, DEFAULT_SHA)
        self.assertIsNone(authority)
        self.assertIn("body-sha256", message)

    def test_a_refusal_names_the_sweep_fault_and_the_ae_fault(self):
        """harmonic-forge#1452 AC3."""
        comments = [_comment(1, "ae", "2026-08-15T10:00:00Z", sha="b" * 40),
                    _comment(2, "sweep", "2026-08-15T10:01:00Z", tier="W", body_sha256=self.WRONG)]
        authority, message = c.resolve_gate_authority(comments, DEFAULT_SHA)
        self.assertIsNone(authority)
        self.assertIn("body-sha256", message)
        self.assertIn("; also: AE (", message)

    def test_a_missing_sweep_still_names_the_ae_fault(self):
        authority, message = c.resolve_gate_authority(
            [_comment(1, "ae", "2026-08-15T10:00:00Z", sha="b" * 40)], DEFAULT_SHA)
        self.assertIsNone(authority)
        self.assertIn("no gate-readiness sweep; also: AE (", message)

    def test_an_edited_tier_w_sweep_with_no_ae_names_both(self):
        """harmonic-forge#1452 AC3: a sweep must postdate its AE."""
        authority, message = c.resolve_gate_authority(
            [_comment(2, "sweep", "2026-08-15T10:01:00Z", tier="W", body_sha256=self.WRONG)], DEFAULT_SHA)
        self.assertIsNone(authority)
        self.assertIn("body-sha256", message)
        self.assertIn("; also: no AE comment", message)

    def test_an_unedited_tier_w_sweep_under_an_ae_is_authorized(self):
        body = "Write tier W throughout.\n\nbody text"
        digest = __import__("hashlib").sha256(body.encode()).hexdigest()
        comments = [_comment(1, "ae", "2026-08-15T10:00:00Z"),
                    _comment(2, "sweep", "2026-08-15T10:01:00Z", tier="W", body_sha256=digest)]
        authority, _ = c.resolve_gate_authority(comments, DEFAULT_SHA)
        self.assertIsNotNone(authority)


class RequireTierAndJsonTests(unittest.TestCase):
    """harmonic-forge#878: `--require-tier` refuses an authorization at any
    other tier, and `--json` prints one structured verdict and nothing else --
    what HRSE2's scripts/gate_production_run.py parses."""

    def _run_main(self, comments: list[dict], argv: list[str]) -> str:
        import contextlib
        import io
        out = io.StringIO()
        with mock.patch.object(c, "current_repo", return_value="vitalharmony/hrse"), \
             mock.patch.object(c, "fetch_comments", return_value=comments), \
             mock.patch.object(c, "current_head_sha", return_value=DEFAULT_SHA), \
             mock.patch.object(c, "tier_w_availability", return_value="AVAILABILITY LINE"), \
             contextlib.redirect_stdout(out):
            c.main(["--issue", "1867", *argv])
        return out.getvalue()

    def _ae_and_sweep(self, tier: str) -> list[dict]:
        return [_comment(1, "ae", "2026-08-15T09:00:00Z"),
                _comment(2, "sweep", "2026-08-15T10:00:00Z", tier=tier)]

    def test_require_tier_p_refuses_a_tier_w_sweep(self):
        with self.assertRaises(SystemExit):
            self._run_main(self._ae_and_sweep("W"), ["--require-tier", "P"])

    def test_require_tier_p_refuses_a_tier_r_sweep_with_no_ae(self):
        with self.assertRaises(SystemExit):
            self._run_main([_comment(1, "sweep", "2026-08-15T10:00:00Z", tier="R")],
                           ["--require-tier", "P"])

    def test_require_tier_p_still_refuses_an_ae_at_another_sha(self):
        comments = [_comment(1, "ae", "2026-08-15T09:00:00Z", sha="b" * 40),
                    _comment(2, "sweep", "2026-08-15T10:00:00Z", sha="b" * 40, tier="P")]
        with self.assertRaises(SystemExit):
            self._run_main(comments, ["--require-tier", "P", "--json"])

    def test_require_tier_p_passes_a_tier_p_ae_and_sweep(self):
        self._run_main(self._ae_and_sweep("P"), ["--require-tier", "P"])  # must not raise

    def test_json_prints_exactly_the_structured_verdict(self):
        out = self._run_main(self._ae_and_sweep("P"), ["--require-tier", "P", "--json"])
        self.assertEqual(json.loads(out), {
            "repo": "vitalharmony/hrse",
            "issue": 1867,
            "head_sha": DEFAULT_SHA,
            "tier": "P",
            "authority_url": "https://github.com/vitalharmony/hrse/issues/1#issuecomment-1",
            "authority_id": 1,
            "prod_run": None,
        })
        self.assertNotIn("AVAILABILITY LINE", out)

    def test_default_output_is_unchanged(self):
        out = self._run_main(self._ae_and_sweep("P"), [])
        self.assertIn("[check-lane3-ready] vitalharmony/hrse#1867: sweep", out)
        self.assertIn("tier P -- ready, authorized for", out)
        self.assertIn("AVAILABILITY LINE", out)


def _prod_ae(comment_id: int, action: str | None, sha: str = DEFAULT_SHA, issue: int = 1867,
             footer_sha: str | None = None, updated_at: str | None = None) -> dict:
    """An AE as `l1_post.py --prod-run` posts it: the declaration is a field of
    the reserved footer, never of the body."""
    import hashlib
    import _prod_run
    token = None
    if action is not None:
        token = _prod_run.footer_field(issue, sha, _prod_run.parse_spec(action))
    text = f"## AE — H{issue}\n\nApproved, execute."
    # A real digest, computed exactly as l1_post.py does (harmonic-forge#878 C1c):
    # an AE fixture with no body-sha256 could never survive the digest check.
    digest = hashlib.sha256(_prod_run.covered_text(text, token).encode()).hexdigest()
    field = f" {token};" if token else ""
    body = (f"{text}\n\n<!-- l1-post v1; kind=ae; "
            f"sha={footer_sha or sha};{field} body-sha256={digest}; checks=body-validation -->")
    return {"id": comment_id, "body": body, "created_at": "2026-08-15T09:00:00Z",
            "updated_at": updated_at or "2026-08-15T09:00:00Z",
            "html_url": f"https://github.com/vitalharmony/hrse/issues/1#issuecomment-{comment_id}"}


class RequireProdRunTests(unittest.TestCase):
    """harmonic-forge#878 (R-0377), F878 preclose pass 1 survivors #1-#3: a
    production run is authorized by the newest AE's own declaration of that
    exact action at exactly HEAD -- never a tier, never a carried-forward
    ready-for-l3, never another action."""

    SCRIPT_A = "script=scripts/1-1891-backfill-task-surface-on.py"
    _run_main = RequireTierAndJsonTests._run_main

    def _thread(self, action: str | None, sweep_tier: str = "P") -> list[dict]:
        return [_prod_ae(1, action), _comment(2, "sweep", "2026-08-15T10:00:00Z", tier=sweep_tier)]

    def _refused(self, comments: list[dict], spec: str) -> str:
        import contextlib
        import io
        err = io.StringIO()
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(err):
            self._run_main(comments, ["--require-prod-run", spec, "--json"])
        return err.getvalue()

    def test_the_declared_action_passes_and_is_in_the_json(self):
        out = self._run_main(self._thread(self.SCRIPT_A + ",apply"),
                             ["--require-tier", "P", "--require-prod-run", self.SCRIPT_A + ",apply", "--json"])
        verdict = json.loads(out)
        self.assertEqual(verdict["prod_run"], {"issue": 1867, "sha": DEFAULT_SHA,
                                               "script": "scripts/1-1891-backfill-task-surface-on.py",
                                               "apply": True})
        self.assertEqual(verdict["authority_id"], 1)

    def test_a_wrong_tier_and_a_wrong_action_are_one_refusal(self):
        """harmonic-forge#1452 AC3."""
        import contextlib
        import io
        err = io.StringIO()
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(err):
            self._run_main(self._thread(self.SCRIPT_A, sweep_tier="W"),
                           ["--require-tier", "P", "--require-prod-run", "script=scripts/1-1892-nuke.py", "--json"])
        self.assertIn("tier P is required", err.getvalue())
        self.assertIn("; also: ", err.getvalue())

    def _streams(self, thread, argv):
        """(exit code, stdout, stderr, receipts written)"""
        import contextlib
        import io
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(c, "current_repo", return_value="vitalharmony/hrse"), \
                mock.patch.object(c, "fetch_comments", return_value=thread), \
                mock.patch.object(c, "current_head_sha", return_value=DEFAULT_SHA), \
                mock.patch.object(c, "_record_precheck") as recorded, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as raised:
            c.main(["--issue", "1867", *argv])
        return raised.exception.code, out.getvalue(), err.getvalue(), recorded.call_count

    def test_no_authority_does_not_hide_the_tier_or_the_run(self):
        """harmonic-forge#1452 AC3."""
        sweep = [_comment(2, "sweep", "2026-08-15T10:00:00Z", tier="W")]
        code, _out, err, _n = self._streams(sweep, ["--require-tier", "P"])
        self.assertEqual(code, 1)
        self.assertIn("no AE comment", err)
        self.assertIn("declares tier W, but tier P is required", err)
        _code, _out, err, _n = self._streams([], ["--require-prod-run", self.SCRIPT_A])
        self.assertIn("no gate-readiness sweep", err)
        self.assertIn("tier P is required", err)
        self.assertIn("a fresh AE must carry `--prod-run", err)

    def test_a_sound_ae_with_no_sweep_owes_only_the_sweep(self):
        """harmonic-forge#1452 pass 2: the AE already declares this run at HEAD."""
        ae = self._thread(self.SCRIPT_A)[:1]
        code, _out, err, receipts = self._streams(ae, ["--require-prod-run", self.SCRIPT_A])
        self.assertEqual((code, receipts), (1, 0))
        self.assertIn("no gate-readiness sweep", err)
        self.assertIn("tier P is required -- the fresh sweep must declare it", err)
        self.assertNotIn("fresh AE", err)
        self.assertNotIn("post an AE", err)

    def test_an_ae_a_rework_ended_still_owes_a_fresh_one(self):
        thread = [*self._thread(self.SCRIPT_A)[:1], _comment(9, "rework", "2026-08-15T12:00:00Z")]
        _code, _out, err, _n = self._streams(thread, ["--require-prod-run", self.SCRIPT_A])
        self.assertIn("a fresh AE must carry `--prod-run", err)

    def test_an_argument_fault_is_named_with_the_thread_faults(self):
        for argv, part in ((["--require-prod-run", "nonsense"], "--require-prod-run:"),
                           (["--require-prod-run", self.SCRIPT_A, "--require-tier", "W"], "requires tier P")):
            with self.subTest(argv=argv):
                code, _out, err, _n = self._streams([], argv)
                self.assertEqual(code, 1)
                self.assertIn(part, err)
                self.assertIn("no gate-readiness sweep", err)

    def test_an_argument_fault_alone_still_refuses_with_no_receipt(self):
        """The thread is sound, so the argument fault is the only refusal."""
        for argv in (["--require-prod-run", "nonsense"],
                     ["--require-prod-run", self.SCRIPT_A, "--require-tier", "W"]):
            for extra in ([], ["--json"]):
                with self.subTest(argv=argv, extra=extra):
                    code, out, _err, receipts = self._streams(self._thread(self.SCRIPT_A), [*argv, *extra])
                    self.assertEqual((code, out, receipts), (1, "", 0))

    def test_a_declaration_wrong_in_two_ways_names_both(self):
        thread = self._thread(self.SCRIPT_A)
        import _prod_run
        wanted = _prod_run.parse_spec("script=scripts/1-1892-nuke.py")
        reason = c.prod_run_refusal(thread, thread[0], 99, DEFAULT_SHA, wanted)
        self.assertIn("for issue 1867, not 99", reason)
        self.assertIn("; also: AE (", reason)
        self.assertIn("1-1892-nuke.py", reason)

    def test_an_edited_ae_footer_is_refused(self):
        """harmonic-forge#878 C1c: PATCHing a posted AE's prod-run field to a
        different script with apply:true must not authorize that action."""
        thread = self._thread("script=scripts/1-1892-revive.py")
        ae = thread[0]
        ae["body"] = ae["body"].replace("script:scripts/1-1892-revive.py,apply:false",
                                        "script:scripts/1-1892-nuke.py,apply:true")
        self.assertIn("1-1892-nuke.py", ae["body"])
        err = self._refused(thread, "script=scripts/1-1892-nuke.py,apply")
        # harmonic-forge#1728: the edited AE has no own marker, so `grants`
        # refuses it in resolve_gate_authority before prod_run_refusal runs.
        self.assertIn("not a verified Lane 1 AE", err)

    def test_a_token_relocated_from_the_body_into_the_footer_is_refused(self):
        """Item 5, the reproduced case: an AE posted WITHOUT --prod-run whose
        body ends with the literal token, PATCHed to move the token into the
        footer, must not verify."""
        import hashlib
        import _prod_run
        token = _prod_run.footer_field(1867, DEFAULT_SHA, _prod_run.parse_spec("script=scripts/1-1867-nuke.py,apply"))
        text = f"## AE — H1867\n\nApproved, execute.\n{token}"
        digest = hashlib.sha256(_prod_run.covered_text(text, None).encode()).hexdigest()
        moved = (f"## AE — H1867\n\nApproved, execute.\n\n<!-- l1-post v1; kind=ae; "
                 f"sha={DEFAULT_SHA}; {token}; body-sha256={digest}; checks=body-validation -->")
        thread = [{"id": 1, "body": moved, "created_at": "2026-08-15T09:00:00Z",
                   "updated_at": "2026-08-15T09:00:00Z",
                   "html_url": "https://github.com/vitalharmony/hrse/issues/1#issuecomment-1"},
                  _comment(2, "sweep", "2026-08-15T10:00:00Z", tier="P")]
        # harmonic-forge#1728: refused by `grants` before prod_run_refusal.
        self.assertIn("not a verified Lane 1 AE", self._refused(thread, "script=scripts/1-1867-nuke.py,apply"))

    def test_an_ae_without_a_digest_is_refused(self):
        thread = self._thread("count-label=Task")
        thread[0]["body"] = re.sub(r" body-sha256=[0-9a-f]+;", "", thread[0]["body"])
        self.assertIn("no body-sha256", self._refused(thread, "count-label=Task"))

    def test_count_label_passes(self):
        out = self._run_main(self._thread("count-label=Interpretation"),
                             ["--require-prod-run", "count-label=Interpretation", "--json"])
        self.assertEqual(json.loads(out)["prod_run"]["count_label"], "Interpretation")

    def test_an_ae_naming_script_a_refuses_script_b(self):
        err = self._refused(self._thread(self.SCRIPT_A),
                            "script=scripts/1-1867-rewrite-interpretations.py")
        self.assertIn("authorizes script=scripts/1-1891", err)

    def test_apply_is_refused_under_apply_false(self):
        err = self._refused(self._thread(self.SCRIPT_A), self.SCRIPT_A + ",apply")
        self.assertIn("not script=scripts/1-1891-backfill-task-surface-on.py,apply", err)

    def test_a_dry_run_is_refused_under_apply_true(self):
        self._refused(self._thread(self.SCRIPT_A + ",apply"), self.SCRIPT_A)

    def test_a_count_ae_refuses_a_script(self):
        self._refused(self._thread("count-label=Interpretation"), self.SCRIPT_A)

    def test_a_carried_forward_ready_for_l3_at_a_new_sha_is_refused(self):
        """Survivor #1: the AE+sweep name SHA B; a ready-for-l3 naming HEAD
        carries the gate authority (R-0209) but never a production run.
        harmonic-forge#1694: the cycle's FAIL on SHA B sits in the window."""
        old = "b" * 40
        comments = [_prod_ae(1, self.SCRIPT_A + ",apply", sha=old),
                    _comment(2, "sweep", "2026-08-15T10:00:00Z", sha=old, tier="P"),
                    _gate(3, "FAIL", old),
                    _comment(4, "ready-for-l3", "2026-08-15T11:00:00Z", sha=DEFAULT_SHA)]
        # The gate itself is authorized at HEAD through the carry...
        self._run_main(comments, ["--require-tier", "P"])
        # ...but a production run is not.
        err = self._refused(comments, self.SCRIPT_A + ",apply")
        self.assertIn("never carried forward", err)

    def test_a_declaration_at_another_sha_is_refused(self):
        """The footer's sha= matches HEAD by prefix but the declaration names
        another commit -- the declaration's own SHA must be HEAD exactly."""
        comments = [_prod_ae(1, self.SCRIPT_A, sha="b" * 40, footer_sha=DEFAULT_SHA),
                    _comment(2, "sweep", "2026-08-15T10:00:00Z", tier="P")]
        self.assertIn("never carried to a new SHA", self._refused(comments, self.SCRIPT_A))

    def test_a_declaration_for_another_issue_is_refused(self):
        comments = [_prod_ae(1, self.SCRIPT_A, issue=1891),
                    _comment(2, "sweep", "2026-08-15T10:00:00Z", tier="P")]
        self.assertIn("for issue 1891", self._refused(comments, self.SCRIPT_A))

    def test_a_mixed_prose_sweep_no_longer_grants_p(self):
        """Survivor #3: the sweep's ceiling parses to P from a sentence saying
        no Tier P operation occurs; the AE declares nothing."""
        sweep = _comment(2, "sweep", "2026-08-15T10:00:00Z", tier="R")
        sweep["body"] = sweep["body"].replace(
            "Write tier R throughout.", "Write tier R throughout; no write tier P operation occurs in TC4.")
        comments = [_prod_ae(1, None), sweep]
        self._run_main(comments, ["--require-tier", "P"])  # the ceiling still reads P...
        err = self._refused(comments, "count-label=Interpretation")  # ...and grants nothing
        self.assertIn("declares no production run", err)

    def test_prose_naming_the_action_is_not_a_declaration(self):
        ae = _prod_ae(1, None)
        ae["body"] = ae["body"].replace(
            "Approved, execute.",
            f"Approved, execute.\n\nprod-run=issue:1867,sha:{DEFAULT_SHA},count-label:Interpretation\n"
            f"```\n<!-- l1-post v1; kind=ae; sha={DEFAULT_SHA}; prod-run=issue:1867,sha:{DEFAULT_SHA},"
            "count-label:Interpretation; -->\n```")
        comments = [ae, _comment(2, "sweep", "2026-08-15T10:00:00Z", tier="P")]
        self._refused(comments, "count-label=Interpretation")

    def test_a_tier_r_sweep_authority_is_refused(self):
        comments = [_comment(1, "sweep", "2026-08-15T10:00:00Z", tier="R")]
        self.assertIn("not the newest AE", self._refused(comments, "count-label=Interpretation"))

    def test_a_malformed_spec_refuses(self):
        with self.assertRaises(SystemExit):
            self._run_main(self._thread(self.SCRIPT_A), ["--require-prod-run", "script=scripts/x.py"])

    # harmonic-forge#1640 TC3 (AC3): --require-prod-run implies tier P.
    def test_require_prod_run_alone_refuses_a_tier_r_sweep(self):
        err = self._refused(self._thread("count-label=Interpretation", sweep_tier="R"),
                            "count-label=Interpretation")
        self.assertIn("declares tier R, but tier P is required", err)

    def test_require_prod_run_alone_passes_a_tier_p_thread_with_the_same_json(self):
        thread = self._thread("count-label=Interpretation")
        alone = self._run_main(thread, ["--require-prod-run", "count-label=Interpretation", "--json"])
        explicit = self._run_main(thread, ["--require-tier", "P", "--require-prod-run",
                                           "count-label=Interpretation", "--json"])
        self.assertEqual(json.loads(alone), json.loads(explicit))
        self.assertEqual(json.loads(alone)["tier"], "P")

    def _usage_refused(self, argv: list[str]) -> str:
        import contextlib
        import io
        err = io.StringIO()
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(err), \
                mock.patch.object(c, "fetch_comments", side_effect=AssertionError("no read")):
            c.main(["--issue", "1867", *argv])
        return err.getvalue()

    def test_require_tier_r_or_w_with_require_prod_run_is_a_usage_error(self):
        for tier in ("R", "W"):
            with self.subTest(tier=tier):
                argv = ["--require-tier", tier, "--require-prod-run", "count-label=Interpretation"]
                # harmonic-forge#1452: the precheck form reads on, to name every
                # fault; the marker-setting form still refuses before any read.
                code, out, err, receipts = self._streams(self._thread("count-label=Interpretation"),
                                                         [*argv, "--json"])
                self.assertEqual((code, out, receipts), (1, "", 0))
                self.assertIn("requires tier P", self._usage_refused([*argv, "--mark-active"]))
                self.assertIn(f"--require-prod-run requires tier P; --require-tier {tier} "
                              "cannot authorize a production run", err)
                self.assertNotIn("but tier", err)

    def test_the_usage_error_leaves_a_live_marker_in_place(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "LANE3_ACTIVE"
            marker.touch()
            with mock.patch.object(c, "_marker", return_value=marker):
                self._usage_refused(["--require-tier", "R", "--require-prod-run",
                                     "count-label=Interpretation", "--mark-active"])
            self.assertTrue(marker.exists(), "a usage error must not clear a live LANE3_ACTIVE marker")


class L1PostDigestRoundTripTests(unittest.TestCase):
    """Regression guard for the l1_post.py fix Lane 1 required
    -- the recorded body-sha256 must match what verify_body_sha256() (i.e.
    footer-stripped, rstripped) computes, independent of how many trailing
    newlines the source body happened to have."""

    def _round_trip(self, source_body: str) -> bool:
        import hashlib
        digest = hashlib.sha256(source_body.rstrip("\n").encode()).hexdigest()
        posted_body = source_body.rstrip("\n") + (
            f"\n\n<!-- l1-post v1; kind=sweep; sha={DEFAULT_SHA}; body-sha256={digest} -->\n"
        )
        return c.verify_body_sha256({"body": posted_body})

    def test_zero_trailing_newlines(self):
        self.assertTrue(self._round_trip("Write tier R throughout."))

    def test_one_trailing_newline(self):
        self.assertTrue(self._round_trip("Write tier R throughout.\n"))

    def test_two_trailing_newlines(self):
        self.assertTrue(self._round_trip("Write tier R throughout.\n\n"))


class RoundWindowScopingTests(unittest.TestCase):
    """harmonic-forge#791: hrse#2101's real protocol-post sequence, replayed
    by comment id, kind and sha. Round 1's AE carried forward through a
    round-2 handoff and then a round-2 spec, and Lane 3 gated round 2 twice
    with no AE for it.

    `carry_forward` is fixed WINDOW-scoped (only a handoff/spec strictly
    between the authority and the candidate `ready-for-l3` breaks the carry),
    not thread-globally -- a preclose refuter reproduced live, against
    hrse#2095's real thread, that a thread-global "any newer spec/handoff
    anywhere" check false-refuses a legitimate carry-forward whenever an
    UNRELATED spec for separate work sits on the same issue after the
    candidate `ready-for-l3`. `InterleavedWorkstreamTests` below is that
    replay.
    """

    T = "2026-09-27T00:00:00Z"
    ROUND_1 = [
        _comment(5851011782, "handoff", T, sha="cf097489"),
        _comment(5851858894, "handoff", T, sha="cf097489"),
        _comment(5852328795, "ready-for-l3", T, sha="85564917"),
        _comment(5852444586, "rework", T, sha="85564917"),
        _comment(5852649394, "ready-for-l3", T, sha="829f8e54"),
        _comment(5852721664, "spec", T, sha="-"),
        _comment(5852764884, "ae", T, sha="829f8e54"),
        _comment(5852765265, "sweep", T, sha="829f8e54"),
        # harmonic-forge#1694: the round's real PASS (Head-SHA 829f8e54, the
        # AE's SHA), the gate report that lets the rebase below carry the AE.
        _gate(5852800009, "PASS", "829f8e54"),
    ]
    REBASE = [_comment(5853299906, "ready-for-l3", T, sha="524ef3c7")]
    ROUND_2 = [
        _comment(5853949813, "handoff", T, sha="17e7630b"),
        _comment(5854113886, "rework", T, sha="1aca6444"),
        _comment(5854339981, "ready-for-l3", T, sha="21e587db"),
    ]
    ROUND_2_SPEC = [_comment(5857537661, "spec", T, sha="-")]
    ROUND_2_AE = [
        _comment(5857586993, "ae", T, sha="21e587db"),
        _comment(5857587454, "sweep", T, sha="21e587db"),
    ]

    def _run(self, comments, head_sha):
        with mock.patch.object(c, "current_branch", return_value="fix/2101-x"), \
             mock.patch.object(c, "current_repo", return_value="vitalharmony/hrse"), \
             mock.patch.object(c, "issue_for_branch", return_value=2101), \
             mock.patch.object(c, "fetch_comments", return_value=comments), \
             mock.patch.object(c, "current_head_sha", return_value=head_sha), \
             mock.patch.object(c, "tier_w_availability", return_value=None):
            c.main([])

    def _refused(self, comments, head_sha):
        err = __import__("io").StringIO()
        with mock.patch("sys.stderr", err), self.assertRaises(SystemExit):
            self._run(comments, head_sha)
        return err.getvalue()

    def test_the_rebase_carry_forward_still_passes(self):
        """5853299906: a rebase-only ready-for-l3 under round 1's AE, with
        no round artifact between the AE and it, and the round's PASS
        (5852800009) on the AE's SHA. The case carry-forward exists for --
        it must keep working."""
        self._run(self.ROUND_1 + self.REBASE, "524ef3c7")

    def test_round_2_gate_1_is_refused_a_handoff_sits_in_the_carry_window(self):
        """The state Lane 3 gated at 5854445232: the round-2 handoff sits
        strictly between round 1's AE and the ready-for-l3 that would carry
        it to 21e587db."""
        msg = self._refused(self.ROUND_1 + self.REBASE + self.ROUND_2, "21e587db")
        self.assertIn("authorizes sha=829f8e54", msg)
        self.assertIn("21e587db", msg)

    def test_round_2_gate_2_is_also_refused_a_spec_now_sits_in_the_window_too(self):
        """The state Lane 3 gated at 5857564292, three minutes after its
        spec. The spec's id is still less than the ready-for-l3's, so it is
        still inside the (AE, ready-for-l3) window."""
        self._refused(self.ROUND_1 + self.REBASE + self.ROUND_2 + self.ROUND_2_SPEC, "21e587db")

    def test_a_handoff_is_recognized_by_heading_even_with_the_wrong_kind_footer(self):
        """Preclose finding: a spec/handoff posted via `--kind discussion`
        (the sanctioned-transport default) must still count -- 74 of 98 real
        gate reports in this house carry no matching kind footer either."""
        mis_kinded_handoff = _comment(5853949813, "discussion", self.T, sha="17e7630b")
        mis_kinded_handoff["body"] = "## Handoff: something new\n\n" + mis_kinded_handoff["body"]
        comments = self.ROUND_1 + self.REBASE + [mis_kinded_handoff] + [
            _comment(5854113886, "rework", self.T, sha="1aca6444"),
            _comment(5854339981, "ready-for-l3", self.T, sha="21e587db"),
        ]
        self._refused(comments, "21e587db")

    def test_round_2_passes_once_its_own_ae_and_sweep_exist(self):
        self._run(self.ROUND_1 + self.REBASE + self.ROUND_2 + self.ROUND_2_SPEC + self.ROUND_2_AE,
                  "21e587db")

    #: No `ae` comment at all -- isolates the no-AE tier-R fallback path.
    #: AE always takes precedence when present (main()'s original,
    #: unmodified behaviour: an AE that exists but does not cover head_sha
    #: is a hard failure, it never falls through to tier-R), so a fixture
    #: containing an AE would pass or fail these tests for the wrong
    #: reason -- exactly what made the first draft of these three vacuous.
    NO_AE = [_comment(5853949813, "handoff", "2026-09-27T00:00:00Z", sha="17e7630b")]

    def test_a_tier_r_sweep_authorizes_without_an_ae(self):
        """The existing no-AE tier-R path still works."""
        comments = self.NO_AE + [_comment(5857600000, "sweep", self.T, sha="21e587db", tier="R")]
        self._run(comments, "21e587db")

    def test_a_tampered_tier_r_sweep_is_refused(self):
        """Preclose finding (4 of 5 lenses, independently): the tier-R branch
        must apply the SAME body-sha256 tamper check the gate-start path
        always has -- not a second, weaker copy. The recorded digest is for
        the tier-W body this sweep originally announced; the body was then
        edited to say tier R without updating the digest."""
        digest = c.hashlib.sha256(b"Write tier W throughout.\n\nbody text").hexdigest()
        tampered = _comment(5857600001, "sweep", self.T, sha="21e587db", tier="R",
                            body_sha256=digest)
        self._refused(self.NO_AE + [tampered], "21e587db")

    def test_a_tier_w_sweep_never_authorizes(self):
        """Preclose finding: the tier check must actually discriminate --
        mutating it to accept any tier must be caught."""
        comments = self.NO_AE + [_comment(5857600002, "sweep", self.T, sha="21e587db", tier="W")]
        self._refused(comments, "21e587db")


class InterleavedWorkstreamTests(unittest.TestCase):
    """harmonic-forge#791 preclose finding, reproduced against hrse#2095's
    REAL thread (fetched live): a carry-forward for one piece of work must
    not be defeated by an unrelated spec, posted for SEPARATE work on the
    same issue, that has no AE yet simply because its own approval hasn't
    arrived. Window-scoping (RoundWindowScopingTests above) is immune to
    this by construction.

    harmonic-forge#1694 (pass-1 sticky-wicket PATCH, mechanism A, operator
    ruling D109): this thread now REFUSES, by decision. Its FAIL names no SHA,
    so no gate is shown to have run on the AE's SHA, and the ready-for-l3 at
    f2f79105 did not itself carry the AE -- so the PASS at f2f79105 is not a
    gate run under it. The thread shape costs one fresh AE. The refusal is
    "no gate has run", never a round-artifact refusal, so the unrelated later
    specs still do not block anything (the #791 property this test kept)."""

    T = "2026-09-27T00:00:00Z"
    # hrse#2095, comment ids and kinds exactly as fetched live; sha values
    # abbreviated consistently with this file's other fixtures.
    THREAD = [
        _comment(5851088617, "ae", T, sha="4e24ef11"),
        _comment(5852171416, "sweep", T, sha="4e24ef11"),
        # harmonic-forge#1694: the cycle restored from the live thread. The
        # FAIL names no SHA, so it shows no gate ran; the PASS on f2f79105
        # does not either, since the ready-for-l3 at f2f79105 carried nothing
        # (D109). Its two reworks lack `**Test cases:** unchanged` and stay out.
        _gate(5852331368, "FAIL", None),
        _comment(5852612869, "ready-for-l3", T, sha="f2f79105"),
        _gate(5852674689, "PASS", "f2f79105"),
        _comment(5852951693, "ready-for-l3", T, sha="7b201aad"),
        # Unrelated work: the production-backfill spec, posted on the same
        # issue while the embedding-fallback fix above is still awaiting its
        # own gate. No AE for it yet -- its AE (5853318698) arrives only
        # after the PASS below.
        _comment(5852952053, "spec", T, sha="-"),
        _comment(5852978732, "spec", T, sha="-"),
    ]

    def test_the_replay_refuses_for_no_gate_not_for_the_unrelated_spec(self):
        err = __import__("io").StringIO()
        with mock.patch.object(c, "current_branch", return_value="fix/2095-x"), \
             mock.patch.object(c, "current_repo", return_value="vitalharmony/hrse"), \
             mock.patch.object(c, "issue_for_branch", return_value=2095), \
             mock.patch.object(c, "fetch_comments", return_value=self.THREAD), \
             mock.patch.object(c, "current_head_sha", return_value="7b201aad"), \
             mock.patch.object(c, "tier_w_availability", return_value=None), \
             mock.patch("sys.stderr", err), self.assertRaises(SystemExit):
            c.main([])
        self.assertIn("no gate has run", err.getvalue())
        self.assertNotIn("round artifact", err.getvalue())


class ReworkRoundBoundaryTests(unittest.TestCase):
    """harmonic-forge#792 AC3. A rework between the AE and the `ready-for-l3`
    breaks the carry unless it declares `**Test cases:** unchanged`."""

    T = "2026-09-27T00:00:00Z"
    APPROVED = [
        _comment(10, "spec", T, sha="-"),
        _comment(11, "ae", T, sha="1111111"),
        _comment(12, "sweep", T, sha="1111111"),
    ]
    #: harmonic-forge#1694: the FAIL of the FAIL -> rework -> repush cycle.
    FAILED = _gate(13, "FAIL", "1111111")

    def _rework(self, lead: str) -> dict:
        rework = _comment(14, "rework", self.T, sha="1111111")
        rework["body"] = f"## Rework\n\n**Finding:** TC2 fails.\n{lead}**Next:** fix.\n\n" + rework["body"]
        return rework

    def _main(self, comments):
        with mock.patch.object(c, "current_branch", return_value="fix/1-x"), \
             mock.patch.object(c, "current_repo", return_value="vitalharmony/hrse"), \
             mock.patch.object(c, "issue_for_branch", return_value=1), \
             mock.patch.object(c, "fetch_comments", return_value=comments), \
             mock.patch.object(c, "current_head_sha", return_value="2222222"), \
             mock.patch.object(c, "tier_w_availability", return_value=None):
            c.main([])

    def _thread(self, lead: str) -> list[dict]:
        return self.APPROVED + [self.FAILED, self._rework(lead),
                                _comment(15, "ready-for-l3", self.T, sha="2222222")]

    def test_a_rework_that_does_not_declare_its_test_cases_breaks_the_carry(self):
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            self._main(self._thread(""))

    def test_a_rework_that_changes_test_cases_breaks_the_carry(self):
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            self._main(self._thread("**Test cases:** TC3 added.\n"))

    def test_a_qualified_unchanged_still_breaks_the_carry(self):
        """Preclose finding: "unchanged except TC3" changes a test case."""
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            self._main(self._thread("**Test cases:** unchanged except TC3 is new\n"))

    def test_a_rework_with_test_cases_unchanged_keeps_the_carry(self):
        self._main(self._thread("**Test cases:** unchanged\n"))

    def test_the_declaration_is_read_in_its_plain_spelling_too(self):
        self._main(self._thread("Test cases: unchanged\n"))

    def _same_sha_thread(self, lead: str) -> list[dict]:
        """Preclose finding: the rework lands after the AE with no new push."""
        rework = self._rework(lead)
        rework["body"] = rework["body"].replace("sha=1111111", "sha=2222222")
        ae = _comment(11, "ae", self.T, sha="2222222")
        return [self.APPROVED[0], ae, _comment(12, "sweep", self.T, sha="2222222"), rework]

    def test_a_tc_rework_after_an_ae_at_the_same_sha_is_refused(self):
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            self._main(self._same_sha_thread(""))

    def test_a_new_spec_after_an_ae_at_the_same_sha_is_refused(self):
        """Cross-family finding: a new spec at the AE's own SHA is a new round."""
        thread = self._same_sha_thread("**Test cases:** unchanged\n")[:3] + [_comment(14, "spec", self.T, sha="-")]
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            self._main(thread)

    def test_an_unchanged_rework_after_an_ae_at_the_same_sha_is_fine(self):
        self._main(self._same_sha_thread("**Test cases:** unchanged\n"))

    def test_a_rework_before_the_ae_is_outside_the_window(self):
        rework = self._rework("")
        rework["id"] = 9
        self._main([rework] + self.APPROVED + [self.FAILED,
                                               _comment(15, "ready-for-l3", self.T, sha="2222222")])


class GateRanUnderAuthorityTests(unittest.TestCase):
    """harmonic-forge#1694 AC5: an AE (or tier-R sweep) carries to a new SHA
    only when a Lane 3 PASS or FAIL report, on a SHA gated under it, sits
    strictly between it and the carrying `ready-for-l3`."""

    T = "2026-11-30T00:00:00Z"
    X, Y, Z = "1" * 40, "2" * 40, "3" * 40
    APPROVED = [_comment(10, "spec", T, sha="-"), _comment(11, "ae", T, sha=X),
                _comment(12, "sweep", T, sha=X)]

    def _authority(self, comments, head_sha=Y):
        return c.resolve_gate_authority(comments, head_sha)

    def _refused(self, comments, head_sha=Y) -> str:
        authority, message = self._authority(comments, head_sha)
        self.assertIsNone(authority, message)
        return message

    def _carried(self, comments, head_sha=Y) -> dict:
        authority, message = self._authority(comments, head_sha)
        self.assertIsNotNone(authority, message)
        return authority

    def test_no_gate_report_in_the_window_refuses_naming_the_ae(self):
        """hrse#2933's shape after a Lane 1 rebase. Kill check 5."""
        message = self._refused(self.APPROVED + [_comment(13, "ready-for-l3", self.T, sha=self.Y)])
        self.assertIn("no gate has run", message)
        self.assertIn(self.APPROVED[1]["html_url"], message)
        self.assertIn(f"fresh AE at {self.Y}", message)

    def test_the_refusal_reaches_main(self):
        comments = self.APPROVED + [_comment(13, "ready-for-l3", self.T, sha=self.Y)]
        err = __import__("io").StringIO()
        with mock.patch.object(c, "current_repo", return_value="vitalharmony/hrse"), \
             mock.patch.object(c, "fetch_comments", return_value=comments), \
             mock.patch.object(c, "current_head_sha", return_value=self.Y), \
             mock.patch("sys.stderr", err), self.assertRaises(SystemExit):
            c.main(["--issue", "2933"])
        self.assertIn("no gate has run", err.getvalue())

    def test_a_lane3_fail_on_the_ae_sha_carries(self):
        """The control for kill check 5: R-0209's FAIL -> repush cycle."""
        carry = self._carried(self.APPROVED + [_gate(13, "FAIL", self.X),
                                               _comment(14, "ready-for-l3", self.T, sha=self.Y)])
        self.assertEqual(carry["id"], 14)

    def test_a_lane3_pass_on_the_ae_sha_carries(self):
        self._carried(self.APPROVED + [_gate(13, "PASS", self.X),
                                       _comment(14, "ready-for-l3", self.T, sha=self.Y)])

    def test_an_abbreviated_gated_sha_matches(self):
        self._carried(self.APPROVED + [_gate(13, "FAIL", self.X[:8]),
                                       _comment(14, "ready-for-l3", self.T, sha=self.Y)])

    def test_a_lane_unset_gate_report_does_not_count(self):
        """Kill check 6 (posted-by=LANE3)."""
        self._refused(self.APPROVED + [_gate(13, "FAIL", self.X, poster="LANE-unset"),
                                       _comment(14, "ready-for-l3", self.T, sha=self.Y)])

    def test_a_lane1_gate_report_does_not_count(self):
        self._refused(self.APPROVED + [_gate(13, "FAIL", self.X, poster="LANE1"),
                                       _comment(14, "ready-for-l3", self.T, sha=self.Y)])

    def test_an_edited_gate_report_does_not_count(self):
        """Kill check 6 (body-sha256 intact). Pass-2 finding J: text appended
        after a valid footer, so the classifier still reads the footer as the
        comment's own and only `verify_body_sha256` rejects it. Dropping that
        check carries the AE (the control below)."""
        report = _gate(13, "FAIL", self.X)
        report["body"] += "Appended after posting.\n"
        self.assertEqual(c._own_kind(report), ("l3", "gate-result"))
        self.assertFalse(c.verify_body_sha256(report))
        self._refused(self.APPROVED + [report, _comment(14, "ready-for-l3", self.T, sha=self.Y)])
        self._carried(self.APPROVED + [_gate(13, "FAIL", self.X),
                                       _comment(14, "ready-for-l3", self.T, sha=self.Y)])

    def test_a_gate_report_without_a_digest_does_not_count(self):
        """Kill check 6 (body-sha256 present)."""
        self._refused(self.APPROVED + [_gate(13, "FAIL", self.X, digest=False),
                                       _comment(14, "ready-for-l3", self.T, sha=self.Y)])

    def test_a_blocked_report_does_not_count(self):
        """Kill check 7 (K10): Lane 3's BLOCKED (the gate could not run) on the
        authority's own SHA X, then a ready-for-l3 at Y. Since D109 only a
        report on X can count, so the BLOCKED must sit on X for the verdict
        filter to be what refuses; the FAIL control on X carries."""
        self._refused(self.APPROVED + [_gate(13, "BLOCKED", self.X),
                                       _comment(14, "ready-for-l3", self.T, sha=self.Y)])
        self._carried(self.APPROVED + [_gate(13, "FAIL", self.X),
                                       _comment(14, "ready-for-l3", self.T, sha=self.Y)])

    def test_a_report_for_another_sha_does_not_count(self):
        """Kill check 8: a FAIL naming Z, with no ready-for-l3 at Z."""
        self._refused(self.APPROVED + [_gate(13, "FAIL", self.Z),
                                       _comment(14, "ready-for-l3", self.T, sha=self.Y)])

    def test_a_report_naming_no_sha_does_not_count(self):
        self._refused(self.APPROVED + [_gate(13, "FAIL", None),
                                       _comment(14, "ready-for-l3", self.T, sha=self.Y)])

    def test_a_refused_ready_for_l3_never_supplies_a_carried_sha(self):
        """Sticky-wicket PATCH mechanism A (operator ruling D109): AE(X),
        sweep(X), ready(Y) that Lane 3 refused, a FAIL at Y, ready(Y) re-posted,
        head Y. The ready-for-l3 at Y did not itself carry the AE (no gate had
        run under it), so the FAIL at Y shows nothing. The flat list of every
        earlier ready-for-l3 SHA authorized it."""
        message = self._refused(self.APPROVED + [_comment(13, "ready-for-l3", self.T, sha=self.Y),
                                                 _gate(14, "FAIL", self.Y),
                                                 _comment(15, "ready-for-l3", self.T, sha=self.Y)])
        self.assertIn("no gate has run", message)

    def test_a_ready_for_l3_that_carried_the_ae_carries_onward(self):
        """Mechanism A's control: AE(X), FAIL at X, ready(Y), PASS at Y,
        ready(Z), head Z. The FAIL at X is a gate run under the AE, so the
        ready-for-l3 at Y carried it and the one at Z does too."""
        carry = self._carried(self.APPROVED + [_gate(13, "FAIL", self.X),
                                               _comment(14, "ready-for-l3", self.T, sha=self.Y),
                                               _gate(15, "PASS", self.Y),
                                               _comment(16, "ready-for-l3", self.T, sha=self.Z)],
                              head_sha=self.Z)
        self.assertEqual(carry["id"], 16)

    def test_a_non_ready_for_l3_lane1_comment_never_supplies_a_gated_sha(self):
        """Mechanism H: a Lane 1 rework at sha=Y (declaring its test cases
        unchanged, so it is no round artifact), a FAIL at Y, ready(Y), head Y.
        No gate ran on the AE's SHA, so it refuses; a gated-under list that
        took any comment's footer SHA authorized it."""
        rework = _comment(13, "rework", self.T, sha=self.Y)
        rework["body"] = "## Rework\n\n**Test cases:** unchanged\n\n" + rework["body"]
        message = self._refused(self.APPROVED + [rework, _gate(14, "FAIL", self.Y),
                                                 _comment(15, "ready-for-l3", self.T, sha=self.Y)])
        self.assertIn("no gate has run", message)

    def test_a_ready_for_l3_after_the_report_is_not_a_carried_sha(self):
        self._refused(self.APPROVED + [_gate(13, "FAIL", self.Z),
                                       _comment(14, "ready-for-l3", self.T, sha=self.Z),
                                       _comment(15, "ready-for-l3", self.T, sha=self.Y)])

    def test_a_report_after_the_carrying_ready_for_l3_does_not_count(self):
        self._refused(self.APPROVED + [_comment(13, "ready-for-l3", self.T, sha=self.Y),
                                       _gate(14, "FAIL", self.X)])

    def test_a_report_before_the_authority_does_not_count(self):
        self._refused([_gate(9, "FAIL", self.X)] + self.APPROVED
                      + [_comment(13, "ready-for-l3", self.T, sha=self.Y)])

    def test_a_tier_r_sweep_needs_a_gate_report_too(self):
        sweep = _comment(12, "sweep", self.T, sha=self.X, tier="R")
        message = self._refused([sweep, _comment(13, "ready-for-l3", self.T, sha=self.Y)])
        self.assertIn("no gate has run", message)
        self.assertIn(sweep["html_url"], message)
        self._carried([sweep, _gate(13, "FAIL", self.X),
                       _comment(14, "ready-for-l3", self.T, sha=self.Y)])

    def test_the_ae_at_its_own_sha_needs_no_gate_report(self):
        self._carried(self.APPROVED, head_sha=self.X)


class RetestRoundTests(unittest.TestCase):
    """harmonic-forge#1694 AC6: an AE or sweep posted before a Lane 1 `retest`
    authorizes nothing after it."""

    T = "2026-11-30T00:00:00Z"
    X, Y = "1" * 40, "2" * 40
    APPROVED = [_comment(10, "spec", T, sha="-"), _comment(11, "ae", T, sha=X),
                _comment(12, "sweep", T, sha=X), _gate(13, "FAIL", X)]

    def _retest(self, comment_id):
        return _comment(comment_id, "retest", self.T, sha=self.X)

    def _refused(self, comments, head_sha):
        authority, message = c.resolve_gate_authority(comments, head_sha)
        self.assertIsNone(authority, message)
        return message

    def test_retest_is_a_round_kind(self):
        self.assertIn("retest", c.ROUND_KINDS)

    def test_a_retest_at_the_same_sha_refuses(self):
        """Kill check 9 (`retest` in ROUND_KINDS)."""
        message = self._refused(self.APPROVED + [self._retest(14)], self.X)
        self.assertIn(self._retest(14)["html_url"], message)

    def test_a_retest_before_the_carrying_ready_for_l3_refuses(self):
        self._refused(self.APPROVED + [self._retest(14),
                                       _comment(15, "ready-for-l3", self.T, sha=self.Y)], self.Y)

    def test_a_retest_after_the_carrying_ready_for_l3_refuses(self):
        """Kill check 10: outside the (authority, candidate) window."""
        message = self._refused(self.APPROVED + [_comment(14, "ready-for-l3", self.T, sha=self.Y),
                                                 self._retest(15)], self.Y)
        self.assertIn(self._retest(15)["html_url"], message)

    def test_a_retest_with_a_trailing_decoy_footer_still_ends_the_ae(self):
        """Sticky-wicket PATCH mechanism C: a retest whose own footer is
        `kind=retest`, followed by an indented, digest-valid `kind=discussion`
        decoy footer. The belt's classifier (the reader `lane1_rebase` admits
        with) reads it as a retest, so the AC6 guard must too. A guard reading
        the raw last footer saw `discussion` and authorized the carry."""
        retest = {**self._retest(15), "body": decoy_retest(self.X, 13)}
        self.assertEqual(c._own_kind(retest), ("l1", "retest"))
        self.assertTrue(c.verify_body_sha256(retest))
        message = self._refused(self.APPROVED + [_comment(14, "ready-for-l3", self.T, sha=self.Y),
                                                 retest], self.Y)
        self.assertIn(retest["html_url"], message)

    def test_an_edited_retest_still_ends_the_ae(self):
        """Pass-2 finding I-3 (cross-family A6): a retest whose body was edited
        after posting (its digest no longer verifies, so `_own_kind` is None)
        still ends the authority, on the carry path and at its own SHA. Reading
        the strict classifier there carried the AE."""
        import hashlib  # noqa: PLC0415
        prefix = "## Retest\n\n**Finding:** TC3\n**Ruling:** Retest\n**Next:** re-test"
        digest = hashlib.sha256(prefix.encode()).hexdigest()
        body = (f"{prefix.replace('TC3', 'TC4')}\n\n<!-- l1-post v1; kind=retest; sha={self.X}; "
                f"gate-result=13; body-sha256={digest} -->")
        retest = {**self._retest(15), "body": body}
        self.assertIsNone(c._own_kind(retest))
        message = self._refused(self.APPROVED + [_comment(14, "ready-for-l3", self.T, sha=self.Y),
                                                 retest], self.Y)
        self.assertIn(retest["html_url"], message)
        self._refused(self.APPROVED + [{**retest, "id": 14}], self.X)

    def test_a_retest_behind_a_fenced_footer_ends_the_ae_at_its_own_sha(self):
        """The round-artifact check's first-match `FOOTER_KIND` reads an
        earlier fenced `kind=discussion` footer; `may_be(retest)` still sees
        the retest's own visible footer, so the AE at its own SHA ends."""
        body = ("## Retest\n\nQuoted:\n\n```\n<!-- l1-post v1; kind=discussion -->\n```\n\n"
                f"<!-- l1-post v1; kind=retest; sha={self.X}; gate-result=13 -->")
        retest = {**self._retest(14), "body": body}
        self.assertEqual(c.FOOTER_KIND.search(body).group(1), "discussion")
        message = self._refused(self.APPROVED + [retest], self.X)
        self.assertIn(retest["html_url"], message)

    def test_an_edited_retest_ends_a_tier_r_sweep(self):
        import hashlib  # noqa: PLC0415
        prefix = "## Retest\n\n**Finding:** TC3"
        body = (f"{prefix} edited\n\n<!-- l1-post v1; kind=retest; sha={self.X}; gate-result=13; "
                f"body-sha256={hashlib.sha256(prefix.encode()).hexdigest()} -->")
        sweep = _comment(12, "sweep", self.T, sha=self.X, tier="R")
        retest = {**self._retest(15), "body": body}
        self._refused([sweep, _gate(13, "FAIL", self.X),
                       _comment(14, "ready-for-l3", self.T, sha=self.Y), retest], self.Y)

    def test_a_retest_before_the_authority_does_not_matter(self):
        thread = [self._retest(5)] + self.APPROVED + [_comment(14, "ready-for-l3", self.T, sha=self.Y)]
        authority, message = c.resolve_gate_authority(thread, self.Y)
        self.assertIsNotNone(authority, message)

    def test_a_fresh_ae_after_the_retest_authorizes(self):
        thread = self.APPROVED + [self._retest(14), _comment(15, "ae", self.T, sha=self.Y),
                                  _comment(16, "sweep", self.T, sha=self.Y)]
        authority, message = c.resolve_gate_authority(thread, self.Y)
        self.assertEqual(authority["id"], 15, message)


def _digest(text: str) -> str:
    """The `body-sha256` `l1_post` writes for `text` (no prod-run token)."""
    import hashlib  # noqa: PLC0415
    import _prod_run  # noqa: PLC0415
    return hashlib.sha256(_prod_run.covered_text(text, None).encode()).hexdigest()


def decoy_first(real_kind: str, real_sha: str, decoy_kind: str, decoy_sha: str,
                prose: str = "Approved.") -> str:
    """harmonic-forge#1728: a body that opens with a 4-space-indented,
    digest-valid footer marker of `decoy_kind`/`decoy_sha`, then prose, then the
    comment's real footer of `real_kind`/`real_sha` with the digest of
    everything above it. A first-match reader sees the decoy; the belt's
    classifier sees the real footer. Modeled on `decoy_retest`."""
    lead = "    "
    decoy = f"<!-- l1-post v1; kind={decoy_kind}; sha={decoy_sha}; body-sha256={_digest(lead)} -->"
    head = f"{lead}{decoy}\n\n{prose}"
    return f"{head}\n\n<!-- l1-post v1; kind={real_kind}; sha={real_sha}; body-sha256={_digest(head)} -->"


def _raw(comment_id: int, body: str, created_at: str = "2026-12-01T00:00:00Z",
         updated_at: str | None = None) -> dict:
    return {"id": comment_id, "body": body, "created_at": created_at,
            "updated_at": updated_at or created_at,
            "html_url": f"https://github.com/vitalharmony/hrse/issues/1#issuecomment-{comment_id}"}


def _signed(comment_id: int, kind: str, sha: str, prose: str = "Approved.",
            updated_at: str | None = None) -> dict:
    """A comment as `l1_post` posts it: one footer with a valid digest.
    `updated_at` later than `created_at` is GitHub's record of an edit (the
    digest was recomputed, so it still verifies)."""
    body = f"{prose}\n\n<!-- l1-post v1; kind={kind}; sha={sha}; body-sha256={_digest(prose)} -->"
    return _raw(comment_id, body, updated_at=updated_at)


class VerifiedFooterReaderTests(unittest.TestCase):
    """harmonic-forge#1728: every lane-comment reader in check_lane3_ready
    classifies by the belt's own marker (`may_be` to select or block, `grants`
    to admit), and every sha an admitted comment supplies comes from that same
    own marker, never the first raw `l1-post` match."""

    X, Z, OLD = "1" * 40, "3" * 40, "4" * 40
    HEAD = "2" * 40
    LATER = "2026-12-01T00:05:00Z"
    SWEEP_W = "Write tier W throughout."

    def _ae_sweep_fail(self) -> list[dict]:
        """AE at X, a sweep, and a Lane 3 FAIL at X: the R-0209 carry shape."""
        return [_signed(11, "ae", self.X), _signed(12, "sweep", self.X, self.SWEEP_W),
                _gate(13, "FAIL", self.X)]

    def test_latest_by_kind_ignores_an_indented_decoy_ae(self):
        discussion = _raw(5, decoy_first("discussion", self.X, "ae", self.X))
        self.assertIsNone(c.latest_by_kind([discussion], "ae"))

    def test_latest_by_kind_finds_an_ae_behind_a_decoy(self):
        ae = _raw(5, decoy_first("ae", self.X, "discussion", self.X))
        self.assertEqual(c.latest_by_kind([ae], "ae"), ae)

    def test_an_ae_behind_a_decoy_with_another_sha_does_not_authorize_head(self):
        comments = [_raw(11, decoy_first("ae", self.OLD, "discussion", self.HEAD)),
                    _signed(12, "sweep", self.OLD, self.SWEEP_W)]
        authority, message = c.resolve_gate_authority(comments, self.HEAD)
        self.assertIsNone(authority, message)
        self.assertIn(f"sha={self.OLD}", message)

    def test_a_ready_for_l3_behind_a_decoy_with_another_sha_does_not_carry(self):
        comments = self._ae_sweep_fail() + [
            _raw(14, decoy_first("ready-for-l3", self.Z, "discussion", self.HEAD))]
        self.assertIsNone(c.carry_forward(comments, comments[0], self.HEAD))
        authority, message = c.resolve_gate_authority(comments, self.HEAD)
        self.assertIsNone(authority, message)

    def test_gate_refuses_a_newest_ae_with_a_stale_digest(self):
        stale = _comment(11, "ae", "2026-12-01T00:00:00Z", sha=self.HEAD, body_sha256="0" * 64)
        comments = [stale, _signed(12, "sweep", self.HEAD, self.SWEEP_W)]
        authority, message = c.resolve_gate_authority(comments, self.HEAD)
        self.assertIsNone(authority, message)
        self.assertIn("not a verified Lane 1 AE", message)

    def test_gate_refuses_an_edited_ae_with_a_recomputed_digest(self):
        edited = _signed(11, "ae", self.HEAD, "Approved, edited.", updated_at=self.LATER)
        comments = [edited, _signed(12, "sweep", self.HEAD, self.SWEEP_W)]
        authority, message = c.resolve_gate_authority(comments, self.HEAD)
        self.assertIsNone(authority, message)
        self.assertIn("not a verified Lane 1 AE", message)

    def test_an_edited_ready_for_l3_does_not_carry(self):
        unedited = self._ae_sweep_fail() + [_signed(14, "ready-for-l3", self.HEAD)]
        carried = c.carry_forward(unedited, unedited[0], self.HEAD)
        self.assertIsNotNone(carried)
        self.assertEqual(carried["id"], 14)
        edited = self._ae_sweep_fail() + [_signed(14, "ready-for-l3", self.HEAD, updated_at=self.LATER)]
        self.assertIsNone(c.carry_forward(edited, edited[0], self.HEAD))

    def test_gate_refuses_an_edited_sweep_with_a_recomputed_digest(self):
        comments = [_signed(11, "ae", self.HEAD),
                    _signed(12, "sweep", self.HEAD, self.SWEEP_W + " Edited.", updated_at=self.LATER)]
        authority, message = c.resolve_gate_authority(comments, self.HEAD)
        self.assertIsNone(authority, message)
        self.assertIn("not a verified Lane 1 sweep", message)

    def test_a_tier_r_sweep_behind_a_decoy_with_another_sha_does_not_authorize_head(self):
        sweep = _raw(12, decoy_first("sweep", self.OLD, "discussion", self.HEAD,
                                     prose="Write tier R throughout."))
        authority, message = c.resolve_gate_authority([sweep], self.HEAD)
        self.assertIsNone(authority, message)
        self.assertIn(f"sha={self.OLD}", message)

    def test_a_gate_at_a_decoy_sha_does_not_consume_the_ae(self):
        ae = _raw(11, decoy_first("ae", self.X, "discussion", self.Z))
        comments = [ae, _signed(12, "sweep", self.X, self.SWEEP_W), _gate(13, "FAIL", self.Z),
                    _signed(14, "ready-for-l3", self.HEAD)]
        self.assertIsNone(c.carry_forward(comments, ae, self.HEAD))

    def test_round_artifact_sees_a_spec_behind_a_decoy(self):
        spec = _raw(14, decoy_first("spec", self.X, "discussion", self.X, prose="Cases."))
        self.assertTrue(c._is_round_artifact(spec))
        comments = self._ae_sweep_fail() + [spec, _signed(15, "ready-for-l3", self.HEAD)]
        self.assertIsNone(c.carry_forward(comments, comments[0], self.HEAD))

    def test_carry_candidate_ignores_a_decoy_ready_for_l3(self):
        comments = self._ae_sweep_fail() + [
            _raw(14, decoy_first("discussion", self.HEAD, "ready-for-l3", self.HEAD))]
        self.assertIsNone(c.carry_forward(comments, comments[0], self.HEAD))

    def test_prod_run_reads_the_own_footer(self):
        authority = _raw(11, decoy_first("discussion", self.HEAD, "ae", self.HEAD))
        reason = c.prod_run_refusal([authority], authority, 1867, self.HEAD,
                                    {"script": "scripts/1-1867-x.py", "apply": True})
        self.assertIsNotNone(reason)
        # The refusal names the OWN kind; a first-match read would call it an AE.
        self.assertIn("is a discussion comment", reason)

    # Preclose pass 1 sticky-wicket PATCH (issuecomment-7659598369): the rework
    # exemption clears a boundary, so it reads `grants`; every other possible
    # rework stays a round boundary.
    TC_LINE = "**Test cases:** unchanged"

    def _own_discussion(self, comment_id: int, prose: str) -> dict:
        """`prose`, then the comment's own digest-valid kind=discussion footer."""
        return _raw(comment_id, f"{prose}\n\n<!-- l1-post v1; kind=discussion; posted-by=LANE1; "
                                f"body-sha256={_digest(prose)} -->")

    def test_round_artifact_sees_a_rework_behind_a_decoy(self):
        rework = _raw(14, decoy_first("rework", self.X, "discussion", self.X, prose="Rework: fix TC3."))
        self.assertTrue(c._is_round_artifact(rework))

    def test_a_visible_unverified_rework_marker_does_not_clear_a_new_scope_round(self):
        prose = (f"New scope.\n\n{self.TC_LINE}\n\n<!-- l1-post v1; kind=rework; -->\n\n"
                 "More scope.")
        comments = self._ae_sweep_fail() + [self._own_discussion(14, prose),
                                            _signed(15, "ready-for-l3", self.HEAD)]
        self.assertTrue(c._is_round_artifact(comments[3]))
        authority, message = c.resolve_gate_authority(comments, self.HEAD)
        self.assertIsNone(authority, message)

    def test_a_handoff_mentioning_a_rework_marker_stays_a_round_boundary(self):
        prose = (f"## Handoff\n\nMentions `<!-- l1-post v1; kind=rework -->` inline.\n\n"
                 f"{self.TC_LINE}")
        self.assertTrue(c._is_round_artifact(self._own_discussion(14, prose)))

    def test_an_edited_test_cases_unchanged_rework_breaks_the_carry(self):
        def thread(updated_at):
            return self._ae_sweep_fail() + [
                _signed(14, "rework", self.X, f"Rework.\n\n{self.TC_LINE}", updated_at=updated_at),
                _signed(15, "ready-for-l3", self.HEAD)]
        unedited = thread(None)
        self.assertIsNotNone(c.carry_forward(unedited, unedited[0], self.HEAD))
        edited = thread(self.LATER)
        self.assertIsNone(c.carry_forward(edited, edited[0], self.HEAD))

    def test_a_fenced_test_cases_unchanged_line_does_not_clear_a_round(self):
        """Preclose pass 2 sticky-wicket PATCH (issuecomment-7660034949, P2): a
        granting rework that changes the cases and only quotes a previous
        rework's TC-unchanged line inside a fence stays a round boundary."""
        prose = f"Rework: TC3 is new.\n\n```\n{self.TC_LINE}\n```"
        comments = self._ae_sweep_fail() + [_signed(14, "rework", self.X, prose),
                                            _signed(15, "ready-for-l3", self.HEAD)]
        self.assertTrue(c._is_round_artifact(comments[3]))
        self.assertIsNone(c.carry_forward(comments, comments[0], self.HEAD))

    def test_no_first_match_reader_remains(self):
        """Source guard: no reader in check_lane3_ready classifies by the first
        raw match. `footer_sha` stays defined (first-match) for its readers
        outside this file (`_auto_ae`, `l1_post`, `post_lane_discussion`), the
        follow-up's scope; its `def` line is the one allowed occurrence."""
        source = (Path(__file__).parent / "check_lane3_ready.py").read_text(encoding="utf-8")
        self.assertNotIn("FOOTER_KIND.search(", source)
        self.assertEqual(re.findall(r"footer_sha\(", source), ["footer_sha("])
        self.assertIn("def footer_sha(", source)


if __name__ == "__main__":
    unittest.main()
