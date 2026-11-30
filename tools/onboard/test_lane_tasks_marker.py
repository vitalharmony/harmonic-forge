"""harmonic-forge#1689 AC3: the generated `lane3-begin` floor stamps the
session's owner pid into LANE3_ACTIVE, through the forge's
`tools/lane/lane3_marker.py --print-owner`, and refuses on no owner."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import lane_tasks  # noqa: E402


def floor_body(name: str) -> str:
    block = lane_tasks.render()
    inner = block.split(lane_tasks.BEGIN_MARKER, 1)[1].split(lane_tasks.END_MARKER, 1)[0]
    return tomllib.loads(inner)["tasks"][name]["run"]


def stub_forge(root: Path, owner_output: str, exit_code: int = 0) -> None:
    """A forge `instance.resolve_forge_root` accepts, whose
    `tools/lane/lane3_marker.py` prints `owner_output` as `--print-owner` would.
    The owner is passed in, never read from the test runner's process tree."""
    settings = root / "tools" / "settings"
    settings.mkdir(parents=True, exist_ok=True)
    shutil.copy(HERE.parents[1] / "tools" / "settings" / "instance.py", settings)
    (root / "tools" / "hooks").mkdir(parents=True, exist_ok=True)
    lane = root / "tools" / "lane"
    lane.mkdir(parents=True, exist_ok=True)
    (lane / "lane3_marker.py").write_text(
        "import sys\n"
        "assert sys.argv[1:] == ['--print-owner'], sys.argv\n"
        f"print({owner_output!r})\n"
        f"sys.exit({exit_code})\n", encoding="utf-8")


def run_floor_lane3_begin(repo: Path, forge: Path, home: Path) -> subprocess.CompletedProcess[str]:
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "HARMONIC_FORGE_ROOT": str(forge)}
    return subprocess.run(["bash", "-c", floor_body("lane3-begin")], env=env, cwd=repo,
                          capture_output=True, text=True, timeout=60)


class FloorLane3BeginStampsOwner(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="home with space "))
        self.addCleanup(shutil.rmtree, self.home, True)
        self.repo = self.home / "repo"
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.forge = self.home / "forge root"
        self.marker = self.repo / ".git" / "LANE3_ACTIVE"

    def test_ac3_writes_owner_start_and_worktree(self) -> None:
        stub_forge(self.forge, "4242")
        proc = run_floor_lane3_begin(self.repo, self.forge, self.home)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = self.marker.read_text()
        self.assertTrue(text.endswith("\n"))
        fields = dict(line.split("=", 1) for line in text.splitlines())
        self.assertEqual(list(fields), ["owner_pid", "started_at", "worktree"])
        self.assertEqual(fields["owner_pid"], "4242")
        self.assertIsNotNone(datetime.fromisoformat(fields["started_at"]).tzinfo)
        self.assertEqual(Path(fields["worktree"]).resolve(), self.repo.resolve())

    def test_ac3_empty_or_zero_owner_refuses_and_writes_nothing(self) -> None:
        for output in ("", "0"):
            with self.subTest(output=output):
                stub_forge(self.forge, output)
                proc = run_floor_lane3_begin(self.repo, self.forge, self.home)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("could not resolve this session's owner pid", proc.stderr)
                self.assertFalse(self.marker.exists())

    def test_ac3_a_crashed_print_owner_refuses_and_writes_nothing(self) -> None:
        stub_forge(self.forge, "4242", exit_code=3)
        proc = run_floor_lane3_begin(self.repo, self.forge, self.home)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(self.marker.exists())

    def test_ac3_outside_a_git_repo_stops_before_writing(self) -> None:
        """`set -e`: a failed `git rev-parse` stops the task, never writing to
        `/LANE3_ACTIVE` with an empty git dir."""
        stub_forge(self.forge, "4242")
        outside = self.home / "not a repo"
        outside.mkdir()
        env = {"PATH": os.environ["PATH"], "HOME": str(self.home),
               "HARMONIC_FORGE_ROOT": str(self.forge), "GIT_CEILING_DIRECTORIES": str(self.home)}
        proc = subprocess.run(["bash", "-c", floor_body("lane3-begin")], env=env, cwd=outside,
                              capture_output=True, text=True, timeout=60)
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("marked Lane 3-active", proc.stdout)

    def test_ac3_no_forge_root_refuses(self) -> None:
        env = {"PATH": os.environ["PATH"], "HOME": str(self.home)}
        proc = subprocess.run(["bash", "-c", floor_body("lane3-begin")], env=env, cwd=self.repo,
                              capture_output=True, text=True, timeout=60)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(self.marker.exists())

    def test_ac6_lane3_end_is_unchanged(self) -> None:
        self.assertEqual(floor_body("lane3-end"),
                         'set -e\ngit_dir="$(git rev-parse --absolute-git-dir)"\n'
                         'rm -f "$git_dir/LANE3_ACTIVE"\n'
                         'echo "lane3-end: $(pwd) cleared"\n')


if __name__ == "__main__":
    unittest.main()
