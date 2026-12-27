#!/usr/bin/env python3
"""harmonic-forge#1169 AC1: `FORCE <KEY>: <reason>` writes a pending grant.

The grant store is a temp dir and the head lookup is faked; nothing here
reaches ~/.claude/state/force/ or a real preclose receipt.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "gh"))
import expand_lane_shorthand as m  # noqa: E402
import force_grant  # noqa: E402

HEAD = "c" * 40


def setUpModule() -> None:
    """No test reads a real issue: it has no preclose record (harmonic-forge#1869)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gh"))
    for name, value in (("RUNNER", lambda *_a: mock.Mock(returncode=0, stdout="", stderr="")),
                        ("_CACHE", {})):
        patcher = mock.patch(f"preclose_record.{name}", value)
        patcher.start()
        unittest.addModuleCleanup(patcher.stop)


class ForceTrigger(unittest.TestCase):
    real_covered_head = staticmethod(force_grant.covered_head)

    def setUp(self) -> None:
        self.state = Path(tempfile.mkdtemp())
        for target, attr, value in ((force_grant, "FORCE_STATE_DIR", self.state),
                                    (force_grant, "covered_head", lambda repo, issue: HEAD)):
            patcher = mock.patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop("CLAUDE_CODE_ENTRYPOINT", None)
        # harmonic-forge#1422: tests never touch the operator's archive.
        archive_root = Path(tempfile.mkdtemp())
        (archive_root / ".hf-telemetry-test-root").write_text("")
        env = mock.patch.dict(os.environ, {"HARMONIC_FORGE_TELEMETRY_ARCHIVE": str(archive_root)})
        env.start()
        self.addCleanup(env.stop)

    def force(self, prompt: str, lane: str | None = "1") -> str:
        return m.authorize_force(prompt, "sess-7", lane)

    def grant(self, key: str = "F1166") -> dict | None:
        path = self.state / f"{key}.json"
        return json.loads(path.read_text()) if path.exists() else None

    def test_a_typed_first_line_writes_a_pending_grant_bound_to_the_head(self) -> None:
        receipt = self.force("FORCE F1166: both post-verdict findings fixed")
        self.assertIn("pending plain grant written for F1166", receipt)
        grant = self.grant()
        self.assertEqual((grant["status"], grant["sha"], grant["repo"], grant["issue"]),
                         ("pending", HEAD, "vitalharmony/harmonic-forge", 1166))
        self.assertEqual(grant["reason"], "both post-verdict findings fixed")

    def test_a_provenance_failure_writes_nothing(self) -> None:
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": "sdk-py"}):
            receipt = self.force("FORCE F1166: reason")
        self.assertIn("FORCE REFUSED", receipt)
        self.assertIn("CLAUDE_CODE_ENTRYPOINT", receipt)
        self.assertIsNone(self.grant())

    def test_misplaced_lowercase_or_empty_lines_write_nothing(self) -> None:
        """harmonic-forge#1965 AC2/Q7: a misplaced line draws the placement refusal."""
        for prompt in ("force\u00a0F1166: reason", "\u00a0force F1166: reason",
                       "\nforce\u00a0F1166: reason",
                       "\nFORCE F1166: reason", "  FORCE F1166: reason",
                       "\u00a0FORCE F1166: reason", "force F1166: reason",
                       "\u00a0FORCE\u00a0F1166: reason", "\nFORCE\u00a0F1166: reason",
                       " FORCE 1169: reason", "\u00a0FORCE 1169: reason"):
            with self.subTest(prompt=prompt):
                self.assertIn("honored only as the prompt's first line", self.force(prompt))
                self.assertIsNone(self.grant())
        for prompt in ("FORCE\u00a0F1166: reason", "FORCE 1169: reason"):
            with self.subTest(prompt=prompt):
                self.assertIn("needs a key like F1244", self.force(prompt))
                self.assertIsNone(self.grant())
        self.assertIn("FORCE REFUSED", self.force("FORCE F1166:"))
        self.assertIsNone(self.grant())

    def test_quoted_or_later_lines_are_silent_and_write_nothing(self) -> None:
        """harmonic-forge#1965 AC1: a FORCE line in a fence or quote, or after text, is quotation."""
        for prompt in ("```\nFORCE F1166: reason\n```", "> FORCE F1166: reason",
                       "please\nFORCE F1166: reason", "~~~\nFORCE F1166: reason\n~~~"):
            with self.subTest(prompt=prompt):
                self.assertEqual(self.force(prompt), "")
                self.assertIsNone(self.grant())

    def test_lane_other_than_one_and_a_foreign_key_write_nothing(self) -> None:
        self.assertIn("LANE is '2'", self.force("FORCE F1166: reason", lane="2"))
        self.assertIn("cross-account", self.force("FORCE K12: reason"))
        self.assertIsNone(self.grant())
        self.assertIsNone(self.grant("K12"))

    def test_no_preclose_receipt_writes_nothing(self) -> None:
        with mock.patch.object(force_grant, "covered_head", lambda repo, issue: None):
            self.assertIn("no preclose receipt", self.force("FORCE F1166: reason"))
        self.assertIsNone(self.grant())

    def test_an_unreadable_record_writes_nothing_and_says_why(self) -> None:
        """harmonic-forge#1869: the hook refuses; it never fails with no answer."""
        def unreadable(_repo, _issue):
            raise RuntimeError("the preclose record could not be read.")
        with mock.patch.object(force_grant, "covered_head", unreadable):
            self.assertIn("could not be read", self.force("FORCE F1166: reason"))
        self.assertIsNone(self.grant())

    def test_a_malformed_record_writes_nothing_and_says_why(self) -> None:
        """harmonic-forge#1869: through the real lookup, for a plain and a reforge line."""
        line = json.dumps({"login": "vitalharmony", "body": "## Preclose record — F1166\n\nbroken", "html_url": "u"})
        for prompt in ("FORCE F1166: reason", "FORCE F1166 reforge " + "d" * 40 + ": reason"):
            with self.subTest(prompt=prompt), mock.patch("preclose_record._CACHE", {}), \
                    mock.patch("preclose_record.RUNNER",
                               lambda *_a: mock.Mock(returncode=0, stdout=line, stderr="")), \
                    mock.patch.object(force_grant, "covered_head", self.real_covered_head):
                self.assertIn("does not parse", self.force(prompt))
            self.assertIsNone(self.grant())

    def test_the_grant_binds_to_the_post_verdict_head_through_the_real_lookup(self) -> None:
        """Preclose pass 1, finding 4: covered_head and force_head are not stubbed;
        only the receipt read is, holding a pass at A and a post-verdict check at B."""
        import preclose_check  # noqa: PLC0415
        pass_sha, post_verdict_sha = "a" * 40, "b" * 40
        receipt = {"reviewed_sha": pass_sha, "status": "complete",
                   "pass_history": [{"sha": pass_sha, "surviving": 1}],
                   "post_verdict_check": {"base_sha": pass_sha, "head_sha": post_verdict_sha}}
        with mock.patch.object(force_grant, "covered_head", self.real_covered_head), \
                mock.patch.object(preclose_check, "find_receipt", return_value=receipt):
            self.force("FORCE F1166: post-verdict check clean")
        self.assertEqual(self.grant()["sha"], post_verdict_sha)
        receipt.pop("post_verdict_check")
        with mock.patch.object(force_grant, "covered_head", self.real_covered_head), \
                mock.patch.object(preclose_check, "find_receipt", return_value=receipt):
            self.force("FORCE F1166: no post-verdict check")
        self.assertEqual(self.grant()["sha"], pass_sha)

    def test_a_prompt_without_force_is_silent(self) -> None:
        self.assertEqual(self.force("BATCH F1166"), "")



class ForceModes(ForceTrigger):
    """harmonic-forge#1174 AC1: `FORCE <KEY> [reforge <sha> | cluster]: <reason>`."""

    def test_a_cluster_grant_records_its_mode(self) -> None:
        receipt = self.force("FORCE F1166: x".replace(":", " cluster:", 1))
        self.assertIn("pending cluster grant", receipt)
        self.assertEqual((self.grant()["mode"], self.grant()["sha"]), ("cluster", HEAD))

    def test_the_force_receipt_prints_its_expiry_through_local_time(self) -> None:
        """harmonic-forge#1951 pass 2: the receipt the operator reads is local time."""
        with mock.patch.object(m, "_local_time", lambda value: f"LOCAL<{value}>"):
            receipt = self.force("FORCE F1166: x".replace(":", " cluster:", 1))
        self.assertIn(f"until LOCAL<{self.grant()['expires_at']}>", receipt)

    def test_a_reforge_grant_binds_the_typed_sha_not_the_covered_head(self) -> None:
        with mock.patch.object(force_grant, "covered_head", lambda repo, issue: None):
            receipt = self.force("FORCE F1166 reforge ABCDEF123456: new approach")
        self.assertIn("pending reforge grant", receipt)
        grant = self.grant()
        self.assertEqual((grant["mode"], grant["sha_prefix"], grant["sha"]),
                         ("reforge", "abcdef123456", None))

    def _receipt(self, content) -> Path:
        """Point the current and legacy receipt paths at a temp dir; write
        `content` (a dict as JSON, raw text, or None for no file)."""
        import preclose_check  # noqa: PLC0415
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        path = root / "receipt.json"
        if isinstance(content, dict):
            path.write_text(json.dumps(content))
        elif isinstance(content, str):
            path.write_text(content)
        for target, value in (("receipt_path", mock.MagicMock(return_value=path)),
                              ("legacy_receipt_dir", mock.MagicMock(return_value=root / "legacy"))):
            patcher = mock.patch.object(preclose_check, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        return path

    def test_a_reforge_on_a_head_the_current_receipt_reviewed_writes_nothing(self) -> None:
        """harmonic-forge#1422 AC1: a pass head and the post-verdict head both refuse."""
        self._receipt({"pass_history": [{"sha": "a" * 40}], "post_verdict_check": {"head_sha": "b" * 40}})
        for sha in ("a" * 12, "B" * 12):
            with self.subTest(sha):
                out = self.force(f"FORCE F1166 reforge {sha}: new approach")
                self.assertIn("already reviewed", out)
                self.assertIsNone(self.grant())

    def test_a_corrupt_receipt_refuses_and_names_its_path(self) -> None:
        """Sticky-wicket REFORGE half A: one read, one file, its path named."""
        path = self._receipt("not json")
        out = self.force("FORCE F1166 reforge cccccccccccc: new approach")
        self.assertIn("cannot be read", out)
        self.assertIn(str(path), out)
        self.assertIsNone(self.grant())

    def test_an_unreviewed_head_on_a_receipt_is_granted(self) -> None:
        self._receipt({"pass_history": [{"sha": "a" * 40}]})
        self.force("FORCE F1166 reforge dddddddddddd: new approach")
        self.assertEqual(self.grant()["sha_prefix"], "dddddddddddd")

    def test_the_receipt_archive_is_never_read(self) -> None:
        """R-0381: the archive is not an authorization input."""
        self._receipt(None)
        sys.path.insert(0, str(Path(force_grant.__file__).resolve().parent.parent / "telemetry"))
        import archive  # noqa: PLC0415
        with mock.patch.object(archive, "read", side_effect=AssertionError("archive read")):
            self.force("FORCE F1166 reforge cccccccccccc: new approach")
        self.assertIsNotNone(self.grant())

    def test_a_plan_only_receipt_grants(self) -> None:
        """Reforge pass 1: --plan writes its target to reviewed_sha; a plan never reviewed it."""
        self._receipt({"status": "planned", "reviewed_sha": "f" * 40, "pass_history": []})
        self.force("FORCE F1166 reforge ffffffffffff: new approach")
        self.assertEqual(self.grant()["sha_prefix"], "ffffffffffff")

    def test_a_wrongly_shaped_receipt_refuses_by_path(self) -> None:
        for bad in ({"pass_history": {"sha": "a" * 40}}, {"post_verdict_check": ["x"]},
                    {"pass_history": ["a" * 40]}):
            with self.subTest(bad=bad):
                path = self._receipt(bad)
                out = self.force("FORCE F1166 reforge aaaaaaaaaaaa: new approach")
                self.assertIn(str(path), out)
                self.assertIsNone(self.grant())

    def test_a_legacy_receipt_reviewed_sha_refuses(self) -> None:
        """A pre-#834 receipt records its one pass as reviewed_sha only."""
        self._receipt({"reviewed_sha": "e" * 40})
        out = self.force("FORCE F1166 reforge eeeeeeeeeeee: new approach")
        self.assertIn("already reviewed", out)
        self.assertIsNone(self.grant())

    def test_a_reforge_with_no_receipt_writes_the_grant(self) -> None:
        """AC2, and the receipt-absent case: reviewed_heads is empty, never a refusal."""
        self._receipt(None)
        self.assertEqual(force_grant.reviewed_heads("vitalharmony/harmonic-forge", 1166), set())
        out = self.force("FORCE F1166 reforge dddddddddddd: new approach")
        self.assertIn("pending reforge grant", out)
        self.assertEqual(self.grant()["sha_prefix"], "dddddddddddd")

    def test_reforge_without_sha_refuses(self) -> None:
        self.assertIn("names the head it approves", self.force("FORCE F1166 reforge: new approach"))
        self.assertIsNone(self.grant())

    def test_cluster_with_sha_refuses(self) -> None:
        self.assertIn("takes no SHA", self.force("FORCE F1166 cluster abcdef123456: x"))
        self.assertIsNone(self.grant())

    def test_unknown_mode_refuses_and_writes_nothing(self) -> None:
        self.assertIn("unknown FORCE mode", self.force("FORCE F1166 resolve: x"))
        self.assertIsNone(self.grant())

    def test_malformed_modes_get_their_own_refusal(self) -> None:
        for line in ("FORCE F1166 reforge abc12z456789: x", "FORCE F1166 reforge2: x",
                     "FORCE F1166 reforge " + "a" * 41 + ": x", "FORCE F1166 Reforge abcdef123456: x",
                     "FORCE F1166 REFORGE abcdef123456: x", "FORCE F1166 reforge abc123: x"):
            with self.subTest(line=line):
                receipt = self.force(line)
                self.assertIn("FORCE REFUSED for F1166", receipt)
                self.assertNotIn("first line", receipt)
                self.assertIsNone(self.grant())

    def test_a_replaced_grant_is_named(self) -> None:
        self.force("FORCE F1166: first")
        receipt = self.force("FORCE F1166 cluster: second")
        self.assertIn("replaces the plain grant at cccccccccccc", receipt)

    def test_a_route_grant_binds_the_typed_sha_with_no_receipt(self) -> None:
        """harmonic-forge#1244 AC1 (kill check: the receipt lookup back on route)."""
        with mock.patch.object(force_grant, "covered_head", lambda repo, issue: None):
            receipt = self.force("FORCE F1166 route " + "ABCDEF1234" * 4 + ": release this merge")
        self.assertIn("pending route grant", receipt)
        self.assertIn("then the merge", receipt)
        self.assertNotIn("--force run", receipt)
        grant = self.grant()
        self.assertEqual((grant["mode"], grant["sha_prefix"], grant["sha"], grant["status"]),
                         ("route", "abcdef1234" * 4, None, "pending"))

    def test_route_without_sha_refuses_and_says_why(self) -> None:
        self.assertIn("names the head it releases", self.force("FORCE F1166 route: release"))
        self.assertIsNone(self.grant())

    def test_malformed_route_lines_write_nothing_and_say_why(self) -> None:
        for line, why in (("FORCE F1166 route abc12z456789: x", "not a full 40-character"),
                          ("FORCE F1166 route abc123: x", "not a full 40-character"),
                          ("FORCE F1166 route abcdef123456: x", "not a full 40-character"),
                          ("FORCE F1166 route " + "a" * 41 + ": x", "not a full 40-character"),
                          ("FORCE F1166 route abcdef123456 abcdef123456: x", "names the head it releases"),
                          ("FORCE F1166 Route abcdef123456: x", "unknown FORCE mode")):
            with self.subTest(line=line):
                self.assertIn(why, self.force(line))
                self.assertIsNone(self.grant())

    def test_a_colonless_line_says_the_colon_is_missing(self) -> None:
        for line in ("FORCE F1166 route", "FORCE F1166 route abcdef123456", "FORCE F1166",
                     "FORCE route abcdef123456: release", "FORCE F1166a route abcdef123456: x",
                     "FORCE F1234567 route abcdef123456: x"):
            with self.subTest(line=line):
                receipt = self.force(line)
                self.assertIn("needs a key like F1244 and a colon", receipt)
                self.assertNotIn("first line", receipt)
                self.assertIsNone(self.grant())

    def test_unknown_mode_names_route(self) -> None:
        # `rebase` became a mode in harmonic-forge#1756, so the unknown word is another.
        self.assertIn("`route <sha>`", self.force("FORCE F1166 resolve: x"))

class RebaseMode(ForceTrigger):
    """harmonic-forge#1756 AC4 (TC11, TC16): `FORCE <KEY> rebase <sha>` binds
    the typed 40-hex hand-resolved head, never a head already reviewed."""

    _receipt = ForceModes._receipt

    def test_tc11_a_full_sha_writes_a_rebase_grant_bound_to_it(self) -> None:
        self._receipt({"pass_history": [{"sha": "a" * 40}]})
        with mock.patch.object(force_grant, "covered_head", lambda repo, issue: None):
            receipt = self.force(f"FORCE F1166 rebase {'D' * 40}: hand-resolved belt SKILL.md")
        self.assertIn("pending rebase grant written for F1166", receipt)
        self.assertIn("--rebase-verdict", receipt)
        grant = self.grant()
        self.assertEqual((grant["mode"], grant["sha_prefix"], grant["sha"]),
                         ("rebase", "d" * 40, None))

    def test_tc11_a_short_sha_refuses_and_writes_nothing(self) -> None:
        for line in (f"FORCE F1166 rebase {'d' * 12}: x", "FORCE F1166 rebase: x",
                     f"FORCE F1166 rebase {'d' * 40} {'e' * 40}: x"):
            with self.subTest(line=line):
                receipt = self.force(line)
                self.assertIn("FORCE REFUSED for F1166", receipt)
                self.assertIn("rebase", receipt)
                self.assertIsNone(self.grant())

    def test_tc11_a_reviewed_head_refuses(self) -> None:
        self._receipt({"pass_history": [{"sha": "a" * 40}]})
        out = self.force(f"FORCE F1166 rebase {'a' * 40}: x")
        self.assertIn("already reviewed", out)
        self.assertIn("a rebase binds the hand-resolved head", out)
        self.assertIsNone(self.grant())

    def test_tc16_a_reforge_bound_to_a_rebase_verdict_head_refuses(self) -> None:
        self._receipt({"pass_history": [{"sha": "a" * 40}],
                       "rebase_verdict": {"sha": "d" * 40, "pass_sha": "a" * 40}})
        for line in (f"FORCE F1166 reforge {'d' * 12}: new approach",
                     f"FORCE F1166 rebase {'d' * 40}: again"):
            with self.subTest(line=line):
                out = self.force(line)
                self.assertIn("already reviewed", out)
                self.assertIsNone(self.grant())


class GateMode(ForceTrigger):
    """harmonic-forge#1291: `FORCE <KEY> gate <refusal-id>: <reason>` binds the
    refusal record with that id, never the newest refusal."""

    def setUp(self) -> None:
        super().setUp()
        store = tempfile.mkdtemp()
        patcher = mock.patch.dict(os.environ, {"PRECHECK_GATE_DIR": store})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.gate = m._gate_module()

    def refusal(self, rid: str, fp: str, *, key: str | None = "F1166", session: str = "sess-7") -> None:
        path = self.gate.refusals_dir() / f"{rid}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"id": rid, "session": session, "key": key,
                                    "tool": "tools/gh/preclose_check.py", "mode": "--complete --force",
                                    "fp": fp, "canonical": ["--repo", "R", "--issue", "1166", "--complete"],
                                    "ts": 1.0}))

    def test_gate_grant_binds_typed_refusal_id(self) -> None:
        self.refusal("a" * 12, "1" * 64)
        self.refusal("b" * 12, "2" * 64)  # newer: never the one bound
        receipt = self.force(f"FORCE F1166 gate {'a' * 12}: the refusal was a stale receipt")
        self.assertIn("pending gate grant written for F1166", receipt)
        grant = self.grant()
        self.assertEqual((grant["mode"], grant["arg_fp"], grant["gate_tool"], grant["gate_mode"],
                          grant["gate_refusal_id"]),
                         ("gate", "1" * 64, "tools/gh/preclose_check.py", "--complete --force", "a" * 12))
        self.assertIsNone(grant["sha"])

    def test_gate_force_receipt_echoes_argv(self) -> None:
        self.refusal("a" * 12, "1" * 64)
        receipt = self.force(f"FORCE F1166 gate {'a' * 12}: reason")
        self.assertIn('["--repo", "R", "--issue", "1166", "--complete"]', receipt)
        self.assertIn("tools/gh/preclose_check.py --complete --force", receipt)

    def test_gate_line_without_id_refused(self) -> None:
        self.refusal("a" * 12, "1" * 64)
        self.assertIn("names the refusal it releases", self.force("FORCE F1166 gate: reason"))
        self.assertIn("not a 12-character hex refusal id", self.force("FORCE F1166 gate abc: reason"))
        self.assertIsNone(self.grant())

    def test_unknown_foreign_or_other_session_id_refused(self) -> None:
        self.assertIn("no precheck gate refusal", self.force(f"FORCE F1166 gate {'c' * 12}: reason"))
        self.refusal("d" * 12, "1" * 64, key="F9")
        self.assertIn("is F9's", self.force(f"FORCE F1166 gate {'d' * 12}: reason"))
        self.refusal("e" * 12, "1" * 64, session="other")
        self.assertIn("another session", self.force(f"FORCE F1166 gate {'e' * 12}: reason"))
        self.assertIsNone(self.grant())

    def test_a_keyless_refusal_takes_the_typed_key(self) -> None:
        self.refusal("f" * 12, "3" * 64, key=None)
        self.assertIn("pending gate grant", self.force(f"FORCE F1166 gate {'f' * 12}: reason"))
        self.assertEqual(self.grant()["arg_fp"], "3" * 64)


class ModeSetIsForceGrants(unittest.TestCase):
    """harmonic-forge#1663 (operator D94): the FORCE line parser's mode set is
    `force_grant._AUTHORIZES`, not a list of its own, so a new FORCE mode
    cannot be silently unparsed."""

    def test_every_force_grant_mode_has_an_argument_shape_and_no_other(self) -> None:
        self.assertEqual(set(m._FORCE_ARGS), set(force_grant._AUTHORIZES) - {"plain"})

    def test_a_mode_force_grant_adds_is_refused_by_name_not_unknown(self) -> None:
        modes = {**force_grant._AUTHORIZES, "rollback": "one rollback"}
        with mock.patch.object(force_grant, "_AUTHORIZES", modes):
            reason = m._force_mode(["rollback", HEAD])
            listed = m._force_mode(["resolve"])  # `rebase` is a mode since harmonic-forge#1756
        self.assertIsInstance(reason, str)
        self.assertIn("'rollback' is a force_grant mode this hook has no argument shape", reason)
        self.assertNotIn("unknown FORCE mode", reason)
        self.assertIn("`rollback`", listed)

    def test_a_mode_force_grant_drops_is_unknown_here(self) -> None:
        modes = {k: v for k, v in force_grant._AUTHORIZES.items() if k != "cluster"}
        with mock.patch.object(force_grant, "_AUTHORIZES", modes):
            reason = m._force_mode(["cluster"])
        self.assertIsInstance(reason, str)
        self.assertIn("unknown FORCE mode 'cluster'", reason)
        self.assertEqual(m._force_mode(["cluster"]), ("cluster", None))

    def test_every_listed_mode_parses_with_its_argument(self) -> None:
        args = {"reforge": ["abcdef123456"], "route": [HEAD], "ci-outage": [HEAD], "cluster": [],
                "gate": ["0123456789ab"], "rebase": [HEAD]}
        self.assertEqual(set(args), set(force_grant._AUTHORIZES) - {"plain"})
        for mode, rest in args.items():
            with self.subTest(mode=mode):
                self.assertEqual(m._force_mode([mode, *rest]), (mode, rest[0] if rest else None))
        self.assertEqual(m._force_mode([]), ("plain", None))
        self.assertIn("unknown FORCE mode 'plain'", m._force_mode(["plain"]))


if __name__ == "__main__":
    unittest.main()
