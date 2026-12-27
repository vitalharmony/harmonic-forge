"""The scratch install `test_doctor.py` runs `doctor` against (harmonic-forge#1533)."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "lane"))
from check_installed_lane_sources import LANES  # noqa: E402

#: What `doctor` and `app_install` reach: their own code tree, and the forge they inspect.
CODE = ("tools/onboard", "tools/settings", "tools/lane", "tools/gh", "tools/hooks", "schemas")
GIT = shutil.which("git")
SKIP = shutil.ignore_patterns("__pycache__", "testdata", "test_*.py")
FILLER = '[[project]]\nname = "filler"\nprefix = "F"\nrepo = "filler/filler"\naccount = "filler"\npath = "/filler"\n'


class DoctorCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.home, self.stubs = self.tmp / "home", self.tmp / "stubs"
        self.bin, self.conf = self.home / ".local" / "bin", self.home / ".config"
        for made in (self.bin, self.conf, self.stubs):
            made.mkdir(parents=True)
        (self.tmp / "gitconfig").write_text(
            "[user]\n\tname = t\n\temail = t@example.invalid\n[init]\n\tdefaultBranch = main\n[gc]\n\tauto = 0\n"
            "[maintenance]\n\tauto = false\n[advice]\n\tdetachedHead = false\n", encoding="utf-8")
        self.forge, self.forge_origin = self.tmp / "forge", self.tmp / "forge-origin.git"
        self.manifest = self.forge / "projects.toml"
        self.gh_log = self.tmp / "gh.log"
        self.env = {"HOME": str(self.home), "XDG_CONFIG_HOME": str(self.conf), "GH_ACCT_HOME": str(self.home / "gh"),
                    "PATH": f"{self.bin}:{self.stubs}:/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
                    "GIT_CONFIG_GLOBAL": str(self.tmp / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1",
                    "HARMONIC_FORGE_ROOT": str(self.forge),
                    # The launcher ignores the caller's own, so no case may depend on it.
                    "FORGE_PROJECTS_MANIFEST": str(self.tmp / "callers-own.toml")}
        self.stub("stubs", "gh", f'echo "$* telemetry=$GH_TELEMETRY" >> "{self.gh_log}"')
        self.stub("stubs", "python3", f'exec "{sys.executable}" "$@"')
        self.stub("stubs", "systemd-inhibit", "exit 0")
        self.app_origin = self.tmp / "app-origin.git"
        # The network calls read the scratch origins, and only these two calls: `insteadOf` changes `get-url` too.
        # Any other host is refused, so no case can reach the network.
        self.stub("stubs", "git", f'''case "$*" in
*"ls-remote "*|*"fetch "*) exec env GIT_ALLOW_PROTOCOL=file {GIT} \\
  -c "url.{self.forge_origin}.insteadOf=https://github.com/{self.published()}.git" \\
  -c "url.{self.app_origin}.insteadOf=https://github.com/acme/app.git" "$@" ;;
esac
exec {GIT} "$@"''')
        self.code = self.tmp / "code"
        for part in CODE:
            shutil.copytree(ROOT / part, self.code / part, ignore=SKIP, symlinks=True)
        (self.code / "projects.toml").write_text(FILLER, encoding="utf-8")  # a second checkout's: never the answer
        self._forge_clone()
        self._app_repo()
        self.write_configs()

    def _origin(self, repo: Path, bare: Path, url: str) -> None:
        """`repo`'s origin is a published URL, and `bare` is what stands behind it."""
        self.git("clone", "-q", "--bare", str(repo), str(bare), cwd=self.tmp)
        self.git("remote", "add", "origin", url, cwd=repo)

    def _forge_clone(self) -> None:
        shutil.copytree(ROOT / "tools" / "lane", self.forge / "tools" / "lane", ignore=SKIP, symlinks=True)
        (self.forge / "tools" / "hooks").mkdir()
        (self.forge / "tools" / "hooks" / "README").write_text("fixture\n", encoding="utf-8")
        (self.forge / "README.md").write_text("forge\n", encoding="utf-8")
        self.git("init", "-q", cwd=self.forge)
        self.git("add", ".", cwd=self.forge)
        self.git("commit", "-qm", "seed", cwd=self.forge)
        self.git("tag", "v0.4.0", cwd=self.forge)
        self._origin(self.forge, self.forge_origin, f"https://github.com/{self.published()}.git")
        self.git("switch", "-q", "--detach", "v0.4.0", cwd=self.forge)
        for name in LANES:
            (self.bin / name).symlink_to(self.forge / "tools" / "lane" / name)

    def _app_repo(self) -> None:
        self.app = self.tmp / "src" / "app"
        self.lane2, self.lane3 = (self.app.parent / f"app-{lane}" for lane in ("lane2", "lane3"))
        (self.app / ".claude").mkdir(parents=True)
        (self.app / "README.md").write_text("app\n", encoding="utf-8")
        self.git("init", "-q", cwd=self.app)
        self.git("add", "README.md", cwd=self.app)
        self.git("commit", "-qm", "seed", cwd=self.app)
        self._origin(self.app, self.app_origin, "https://github.com/acme/app.git")
        for lane in (self.lane2, self.lane3):
            self.git("worktree", "add", "-q", "--detach", str(lane), cwd=self.app)

    @staticmethod
    def published() -> str:
        import doctor_forge_checks  # noqa: PLC0415
        return doctor_forge_checks.published_repo()

    def write_configs(self) -> None:
        self.register(lane_slots=True)
        for lane in "123":
            self.slot(lane).mkdir(parents=True, exist_ok=True)
            (self.slot(lane) / "token").write_text("not-a-token\n", encoding="utf-8")
        self.instance("")
        self.overlay()

    def slot(self, lane: str) -> Path:
        with unittest.mock.patch.dict(os.environ, {"GH_ACCT_HOME": self.env["GH_ACCT_HOME"]}):
            import manifest_identity  # noqa: PLC0415
            return manifest_identity.slot_dir(f"acme-lane{lane}")

    def register(self, *, lane_slots: bool | None, path: Path | None = None) -> None:
        """projects.toml: an unrelated repo, and the app repo unless `lane_slots` is None."""
        text = FILLER
        if lane_slots is not None:
            text += (f'[[project]]\nname = "app"\nprefix = "Z"\nrepo = "acme/app"\naccount = "acme"\n'
                     f'path = "{path or self.app}"\n[accounts.acme]\nlane_slots = {str(lane_slots).lower()}\n')
        self.manifest.write_text(text, encoding="utf-8")

    def instance(self, extra: str, overlay: str = "none") -> None:
        import instance  # noqa: PLC0415
        path = instance.config_path(self.env)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'lane_hook_overlay = "{overlay}"\n{extra}', encoding="utf-8")

    def overlay(self, extra: str = "") -> None:
        (self.app / ".claude" / "forge.toml").write_text(
            f'[project]\nname = "app"\nprefix = "Z"\nrepo = "acme/app"\naccount = "acme"\n{extra}', encoding="utf-8")

    def git(self, *args: str, cwd: Path) -> str:
        return subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL).stdout

    def commit(self, repo: Path, message: str) -> None:
        self.git("commit", "-q", "--allow-empty", "-m", message, cwd=repo)

    def stub(self, folder: str, name: str, body: str) -> Path:
        path = self.tmp / folder / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        path.chmod(0o755)
        return path.parent

    def text(self, *args: str, cwd: Path | None = None, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(self.code / "tools/onboard/doctor.py"), *args],
                              cwd=cwd or self.app, env={**self.env, **env}, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, check=False)

    def doctor(self, *args: str, cwd: Path | None = None, **env: str) -> tuple[int, dict]:
        proc = self.text("--json", *args, cwd=cwd, **env)
        self.assertEqual(proc.stderr, "")
        report = json.loads(proc.stdout)
        self.assertEqual(report["exit"], proc.returncode)
        return proc.returncode, report

    @staticmethod
    def found(report: dict, check: str) -> list[dict]:
        return [f for level in ("errors", "warnings", "info") for f in report[level] if f["check"] == check]

    def only(self, report: dict, level: str, check: str) -> dict:
        rows = [f for f in report[level] if f["check"] == check]
        self.assertEqual(len(rows), 1, report[level])
        return rows[0]

    @staticmethod
    def messages(report: dict, level: str) -> str:
        return "\n".join(f["message"] for f in report[level])

    def tree(self) -> dict[str, str]:
        """Every file under the scratch dir but the stub's own log, by content."""
        found = {}
        for folder, dirs, names in os.walk(self.tmp):
            for name in [*names, *(d for d in dirs if os.path.islink(os.path.join(folder, d)))]:
                path = Path(folder, name)
                if path != self.gh_log:
                    found[str(path)] = (os.readlink(path) if path.is_symlink()
                                        else hashlib.sha256(path.read_bytes()).hexdigest())
            found[folder] = "dir"
        return found
