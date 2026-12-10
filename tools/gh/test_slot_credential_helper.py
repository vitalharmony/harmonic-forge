"""harmonic-forge#1577 AC4 / TC4, TC6: the git credential helper serves a
slot's file token for github.com `get` only, by the lane rule, and never the
board slot; `projects_token.py migrate` moves a slot's token to its bare file."""
import io
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import projects_token  # noqa: E402

HELPER = HERE / "slot_credential_helper"


def _load():
    loader = SourceFileLoader("slot_credential_helper", str(HELPER))
    mod = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


REQUEST = "protocol=https\nhost=github.com\n\n"


class Helper(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        for name, tok in (("vitalharmony", "VH"), ("vitalharmony-lane1", "L1"), ("vitalharmony-lane2", "L2"),
                          ("harmonicarchitect", "HA"), ("vitalharmony-projects", "ADMIN")):
            (self.root / name).mkdir()
            (self.root / name / "token").write_text(tok + "\n")
        self.mod = _load()

    def ask(self, argv, env=None, request=REQUEST):
        return self.mod.answer(argv, io.StringIO(request), {"GH_ACCT_HOME": str(self.root), **(env or {})})

    def test_get_for_github_prints_the_slot_token(self):
        self.assertEqual(self.ask([str(self.root / "vitalharmony"), "get"]),
                         "username=x-access-token\npassword=VH\n")

    def test_only_get_for_github_https_prints(self):
        pinned = str(self.root / "vitalharmony")
        self.assertEqual(self.ask([pinned, "store"]), "")
        self.assertEqual(self.ask([pinned, "erase"]), "")
        self.assertEqual(self.ask([pinned, "get"], request="protocol=https\nhost=gitlab.com\n\n"), "")
        self.assertEqual(self.ask([pinned, "get"], request="protocol=http\nhost=github.com\n\n"), "")

    def test_a_lane_serves_its_own_slot_for_the_vitalharmony_account(self):
        self.assertIn("password=L2", self.ask([str(self.root / "vitalharmony"), "get"], {"LANE": "2"}))
        self.assertIn("password=L1", self.ask(["get"], {"LANE": "1"}))
        self.assertIn("password=HA", self.ask([str(self.root / "harmonicarchitect"), "get"], {"LANE": "1"}))

    def test_lane_refuses_projects_and_other_lane_slots(self):
        # TC6: LANE=2 never serves vitalharmony-projects or vitalharmony-lane1.
        for name in ("vitalharmony-projects", "vitalharmony-lane1"):
            self.assertEqual(self.ask([str(self.root / name), "get"], {"LANE": "2"}), "", name)
        self.assertEqual(self.ask([str(self.root / "vitalharmony-projects"), "get"]), "")

    def test_a_slot_outside_the_root_is_not_served(self):
        # Reforge, pass 2 survivor 6: the outside slot's basename names a real slot
        # in the root, so only the outside-root check can refuse it.
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        outside = Path(other.name) / "vitalharmony"
        outside.mkdir()
        (outside / "token").write_text("OUTSIDE\n")
        self.assertEqual(self.ask([str(outside), "get"]), "")
        # Control: the same basename inside the root is served.
        self.assertIn("password=VH", self.ask([str(self.root / "vitalharmony"), "get"]))

    def test_an_inherited_gh_token_never_changes_the_answer(self):
        # Reforge pass 2, survivor 5 (test honesty): git runs the helper with the
        # session's env, so an inherited GH_TOKEN or GITHUB_TOKEN reaches it; the
        # helper still answers the slot's own token, as a real process run.
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.root), "GH_ACCT_HOME": str(self.root),
               "LANE": "2", "GH_TOKEN": "INHERITED", "GITHUB_TOKEN": "INHERITED"}
        result = subprocess.run([sys.executable, str(HELPER), "get"], input=REQUEST,
                                capture_output=True, text=True, env=env)
        self.assertEqual(result.stdout, "username=x-access-token\npassword=L2\n")
        self.assertNotIn("INHERITED", result.stdout)

    def test_the_real_gh_is_never_run(self):
        env = {**os.environ, "GH_ACCT_HOME": str(self.root), "PATH": "/nonexistent"}
        env.pop("LANE", None)
        result = subprocess.run([sys.executable, str(HELPER), str(self.root / "vitalharmony"), "get"],
                                input=REQUEST, capture_output=True, text=True, env=env)
        self.assertEqual(result.stdout, "username=x-access-token\npassword=VH\n")


class Migrate(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.slot = self.root / "vitalharmony-lane2"
        self.slot.mkdir()
        (self.slot / "hosts.yml").write_text(
            "github.com:\n    users:\n        vitalharmony:\n            oauth_token: T2\n"
            "    oauth_token: T2\n    user: vitalharmony\n")

    def test_migrate_moves_the_token_to_a_0600_bare_file(self):
        projects_token.migrate("vitalharmony-lane2", str(self.root))
        bare = self.slot / "token"
        self.assertEqual(bare.read_text().strip(), "T2")
        self.assertEqual(stat.S_IMODE(bare.stat().st_mode), 0o600)
        hosts = (self.slot / "hosts.yml").read_text()
        self.assertNotIn("oauth_token", hosts)
        self.assertIn("user: vitalharmony", hosts)
        self.assertEqual(projects_token.slot_token("vitalharmony-lane2", str(self.root)), "T2")

    def test_migrate_is_idempotent_and_refuses_bad_input(self):
        projects_token.migrate("vitalharmony-lane2", str(self.root))
        self.assertIn("already migrated", projects_token.migrate("vitalharmony-lane2", str(self.root)))
        (self.slot / "hosts.yml").write_text("github.com:\n    oauth_token: A\n    oauth_token: B\n")
        with self.assertRaises(projects_token.MigrateError):
            projects_token.migrate("vitalharmony-lane2", str(self.root))
        with self.assertRaises(projects_token.MigrateError):
            projects_token.migrate("../x", str(self.root))

    def test_a_relogin_after_migration_rotates_the_token(self):
        # harmonic-forge#1577 pass 1: the documented rotation is login, then migrate.
        projects_token.migrate("vitalharmony-lane2", str(self.root))
        (self.slot / "hosts.yml").write_text(
            "github.com:\n    oauth_token: NEWTOK\n    user: vitalharmony\n")
        projects_token.migrate("vitalharmony-lane2", str(self.root))
        self.assertEqual((self.slot / "token").read_text().strip(), "NEWTOK")
        self.assertEqual(stat.S_IMODE((self.slot / "token").stat().st_mode), 0o600)
        self.assertNotIn("oauth_token", (self.slot / "hosts.yml").read_text())
        self.assertEqual(projects_token.slot_token("vitalharmony-lane2", str(self.root)), "NEWTOK")


if __name__ == "__main__":
    unittest.main()
