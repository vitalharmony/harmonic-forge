"""harmonic-forge#1578 AC1: `handoff_owed.discharge` reports a failed store
write as -1 (the obligation may still stand), and a missing store as 0.
Sticky verdict P1: an unreadable file is never a whole-store -1."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import handoff_owed  # noqa: E402

REPO = "o/r"


@unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores directory modes")
class DischargeReportsAFailedWrite(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name) / "handoff_owed"
        patcher = mock.patch.object(handoff_owed, "OWED_DIR", self.store)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _lock(self, mode: int) -> None:
        self.store.chmod(mode)
        self.addCleanup(self.store.chmod, 0o700)

    def test_a_failed_write_returns_minus_one_and_the_record_stands(self):
        self.assertTrue(handoff_owed.record(REPO, 2, "u", key="s1"))
        self._lock(0o500)
        self.assertEqual(handoff_owed.discharge(REPO, 2), -1)
        self.assertEqual([e["issue"] for e in handoff_owed.outstanding("s1")], [2])

    def test_an_unlistable_store_returns_minus_one(self):
        self.assertTrue(handoff_owed.record(REPO, 2, "u", key="s1"))
        self._lock(0o000)
        self.assertEqual(handoff_owed.discharge(REPO, 2), -1)

    def test_an_unrelated_unreadable_file_does_not_fail_the_discharge(self):
        """Sticky verdict P1 (round 2 survivor 1): another session's mode-0 file
        is read as `outstanding()` reads it, never a whole-store -1 (residual R-a)."""
        self.assertTrue(handoff_owed.record(REPO, 2, "u", key="s1"))
        self.assertTrue(handoff_owed.record(REPO, 9, "u", key="s2"))
        locked = self.store / "s2.json"
        locked.chmod(0o000)
        self.addCleanup(locked.chmod, 0o600)
        self.assertEqual(handoff_owed.discharge(REPO, 2), 1)
        self.assertEqual(handoff_owed.outstanding("s1"), [])

    def test_a_missing_store_is_zero(self):
        self.assertEqual(handoff_owed.discharge(REPO, 2), 0)

    def test_a_successful_write_returns_the_count(self):
        handoff_owed.record(REPO, 2, "u", key="s1")
        handoff_owed.record(REPO, 2, "u", key="s2")
        self.assertEqual(handoff_owed.discharge(REPO, 2), 2)
        self.assertEqual(handoff_owed.outstanding("s1"), [])



class ParkedHandoffDischargeCommand(unittest.TestCase):
    """harmonic-forge#1749 AC2: the parked route carries its reason, shell-quoted."""

    def test_the_parked_route_fills_milestone_ack(self):
        command = handoff_owed.discharge_command(
            "o/r", 7, {"kind": "parked-handoff", "milestone": "3.4", "reason": "it's 3.4"})
        self.assertIn("--kind handoff", command)
        self.assertTrue(command.endswith("--milestone-ack='it'\"'\"'s 3.4'"), command)

    def test_a_dash_leading_reason_parses_as_the_ack(self):
        # F1749 preclose pass 1: a reason starting with "-" must reach
        # --milestone-ack as its value, not be read as an option by argparse.
        import argparse
        import shlex
        command = handoff_owed.discharge_command(
            "o/r", 7, {"kind": "parked-handoff", "milestone": "3.4", "reason": "--after-3.3"})
        parser = argparse.ArgumentParser()
        parser.add_argument("--milestone-ack")
        tokens = shlex.split(command)
        # l1-post's own argv: what `mise run l1-post --` hands it.
        args, _ = parser.parse_known_args(tokens[tokens.index("--") + 1:])
        self.assertEqual(args.milestone_ack, "--after-3.3")

    def test_other_routes_carry_no_ack(self):
        self.assertNotIn("--milestone-ack", handoff_owed.discharge_command("o/r", 7, None))


class HandoffFileDischargeCommand(unittest.TestCase):
    """harmonic-forge#1751 AC8: a --handoff-file filing's route renders the exact
    l1-post command with its filled file, never `<handoff.md>`."""

    ROUTE = {"kind": "handoff", "file": "/tmp/my handoff.42.md", "plan_first": "true",
             "flags": ["--cross-repo"]}

    def test_the_route_names_the_filled_file_and_every_flag(self):
        command = handoff_owed.discharge_command("o/r", 42, self.ROUTE)
        self.assertEqual(
            command,
            "mise run l1-post -- --repo o/r --issue 42 --kind handoff "
            "--file '/tmp/my handoff.42.md' --sha origin/main --branch main --plan-first true "
            "--cross-repo")
        self.assertNotIn("<handoff.md>", command)

    def test_a_route_without_a_file_keeps_plan_first_and_the_flags(self):
        """F1751 sticky-wicket PATCH: a failed filled write leaves no file, and the
        repair still carries the route's --plan-first and flags."""
        route = {k: v for k, v in self.ROUTE.items() if k != "file"}
        command = handoff_owed.discharge_command("o/r", 42, route)
        self.assertEqual(
            command,
            "mise run l1-post -- --repo o/r --issue 42 --kind handoff "
            "--file <handoff.md> --sha origin/main --branch main --plan-first true --cross-repo")


if __name__ == "__main__":
    unittest.main()
