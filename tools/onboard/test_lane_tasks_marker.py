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

    def test_ac3_writes_only_owner_and_start(self) -> None:
        """harmonic-forge#1689 REFORGE: only writer-generated values."""
        stub_forge(self.forge, "4242")
        proc = run_floor_lane3_begin(self.repo, self.forge, self.home)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = self.marker.read_text()
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(len(text.splitlines()), 2)
        fields = dict(line.split("=", 1) for line in text.splitlines())
        self.assertEqual(list(fields), ["owner_pid", "started_at"])
        self.assertEqual(fields["owner_pid"], "4242")
        self.assertIsNotNone(datetime.fromisoformat(fields["started_at"]).tzinfo)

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

    def stub_bin(self, name: str, script: str) -> str:
        """A PATH whose `name` runs `script` ahead of the real one."""
        bindir = self.home / "stub bin"
        bindir.mkdir(exist_ok=True)
        path = bindir / name
        path.write_text("#!/bin/sh\n" + script, encoding="utf-8")
        path.chmod(0o755)
        return f"{bindir}{os.pathsep}{os.environ['PATH']}"

    def run_with_path(self, path: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        env = {"PATH": path, "HOME": str(self.home), "HARMONIC_FORGE_ROOT": str(self.forge)}
        return subprocess.run(["bash", "-c", floor_body("lane3-begin")], env=env,
                              cwd=cwd or self.repo, capture_output=True, text=True, timeout=60)

    def temp_files(self, git_dir: Path) -> list[str]:
        return sorted(p.name for p in git_dir.iterdir() if p.name.startswith(".LANE3_ACTIVE."))

    def test_p1_a_failed_rename_keeps_the_previous_marker_and_no_temp_file(self) -> None:
        """pass-1 survivor 1: never a truncated marker. The new content lands
        only by rename, so a failed rename (or the shell killed at that point)
        leaves the previous marker, or none, and the temp file is removed."""
        stub_forge(self.forge, "4242")
        previous = "owner_pid=777\nstarted_at=2026-01-01T00:00:00+00:00\nworktree=/x\n"
        scripts = {"fails": "exit 1\n", "killed": "kill -TERM $PPID\nsleep 5\nexit 1\n"}
        for label, script in scripts.items():
            for prior in (previous, None):
                with self.subTest(label=label, prior=prior is not None):
                    if prior is None:
                        self.marker.unlink(missing_ok=True)
                    else:
                        self.marker.write_text(prior)
                    proc = self.run_with_path(self.stub_bin("mv", script))
                    self.assertNotEqual(proc.returncode, 0)
                    if prior is None:
                        self.assertFalse(self.marker.exists())
                    else:
                        self.assertEqual(self.marker.read_text(), prior)
                    self.assertEqual(self.temp_files(self.marker.parent), [])

    def test_p1_a_successful_write_leaves_no_temp_file(self) -> None:
        stub_forge(self.forge, "4242")
        self.marker.write_text("owner_pid=777\n")
        proc = run_floor_lane3_begin(self.repo, self.forge, self.home)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.marker.read_text().startswith("owner_pid=4242\n"))
        self.assertEqual(self.temp_files(self.marker.parent), [])

    def test_p1r_the_temp_file_is_made_in_the_git_dir(self) -> None:
        """reforge pass-1 survivor: the rename is atomic only within one
        filesystem, so the temp file must live in the git dir itself. Every
        test git dir shares the default temp dir's device, so only the
        recorded mktemp template can show where it went."""
        stub_forge(self.forge, "4242")
        log = self.home / "mktemp args"
        real = shutil.which("mktemp")
        self.assertIsNotNone(real)
        path = self.stub_bin("mktemp", f'printf "%s\\n" "$@" > "{log}"\nexec "{real}" "$@"\n')
        proc = self.run_with_path(path)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        args = log.read_text().splitlines()
        self.assertEqual(len(args), 1, args)
        template = Path(args[0])
        self.assertEqual(template.parent.resolve(), self.marker.parent.resolve())
        self.assertTrue(template.name.startswith(".LANE3_ACTIVE."), template.name)

    def test_a_hostile_worktree_path_cannot_inject_an_owner(self) -> None:
        """REFORGE (pass-1 #2, pass-2 #1-3): the path never reaches the marker,
        so a cwd named to inject `owner_pid=0` writes exactly the stub's owner."""
        stub_forge(self.forge, "4242")
        for name in ("repo\nowner_pid=0", "repo\rowner_pid=0", "trailing newline\n"):
            with self.subTest(name=name):
                repo = self.home / name
                subprocess.run(["git", "init", "-q", str(repo)], check=True)
                proc = self.run_with_path(os.environ["PATH"], cwd=repo)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                lines = (repo / ".git" / "LANE3_ACTIVE").read_text().splitlines()
                self.assertEqual(len(lines), 2)
                self.assertEqual(lines[0], "owner_pid=4242")
                self.assertTrue(lines[1].startswith("started_at="))
                self.assertEqual(self.temp_files(repo / ".git"), [])

    def test_p1_a_failing_date_refuses_with_no_marker(self) -> None:
        """pass-1 survivor 3: `date` failing stops the task under `set -e`
        even when it printed something; nothing is written."""
        stub_forge(self.forge, "4242")
        proc = self.run_with_path(self.stub_bin("date", "echo 2026-01-01T00:00:00+00:00\nexit 1\n"))
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("marked Lane 3-active", proc.stdout)
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.temp_files(self.marker.parent), [])

    def test_p1_an_empty_date_refuses_with_no_marker(self) -> None:
        stub_forge(self.forge, "4242")
        proc = self.run_with_path(self.stub_bin("date", "exit 0\n"))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("could not read the start time", proc.stderr)
        self.assertFalse(self.marker.exists())

    def test_ac6_lane3_end_is_unchanged(self) -> None:
        self.assertEqual(floor_body("lane3-end"),
                         'set -e\ngit_dir="$(git rev-parse --absolute-git-dir)"\n'
                         'rm -f "$git_dir/LANE3_ACTIVE"\n'
                         'echo "lane3-end: $(pwd) cleared"\n')


if __name__ == "__main__":
    unittest.main()
