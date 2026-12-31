"""Fixture repos, home folder and ledgers for the release-review tests."""
from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import measure
import review_preflight

FORGE = "vitalharmony/harmonic-forge"
HRSE = "vitalharmony/hrse"
NOW = datetime.datetime(2026, 12, 29, 12, 0, tzinfo=datetime.UTC)
REGISTRY = """
[[rule]]
id = "R-0001"
hooks = [{script = "guard.py", wired_in = ["forge"]}, "tools/hooks/loose.py"]
[[rule]]
id = "R-0002"
hooks = [{script = "guard.py", wired_in = "project settings, a/b.json"}]
[[rule]]
id = "R-0003"
"""
DRIFT = "import sys\nprint('rule-registry drift: 2 failure(s)', file=sys.stderr)\nsys.exit(1)\n"


def git(path: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True,
                          env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
                               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}).stdout.strip()


class Fixture(unittest.TestCase):
    """A throwaway home, a review root and a forge checkout tagged v0.3.0 and v0.4.0."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.top = Path(folder.name)
        self.home, self.root = self.top / "home", self.top / "reviews"
        self.state = self.home / ".claude" / "state"
        self.state.mkdir(parents=True)
        self.root.mkdir()
        patch = mock.patch.dict(os.environ, {
            "HOME": str(self.home), "HARMONIC_FORGE_TELEMETRY_STORE": str(self.top / "store"),
            "CLAUDE_CODE_SESSION_ID": "s1", "GIT_CEILING_DIRECTORIES": str(self.top)})
        patch.start()
        self.addCleanup(patch.stop)
        self.grants = {FORGE, HRSE}
        for target, name, value in (
                (review_preflight.scan_grant, "live", lambda repo, scope, session: repo in self.grants or None),
                (review_preflight.bounded_scan, "snapshot_path", self.snapshot)):
            stub = mock.patch.object(target, name, value)
            stub.start()
            self.addCleanup(stub.stop)
        self.forge = self.checkout("forge", FORGE)
        self.commit(self.forge, "v0.3.0")
        self.commit(self.forge, "v0.4.0")

    def snapshot(self, repo: str, scope: str) -> Path:
        return self.top / f"{repo.replace('/', '_')}.{scope}.json"

    def write_snapshot(self, repo: str, **change: object) -> None:
        self.snapshot(repo, "open-issues").write_text(json.dumps({
            "fetched_at": NOW.timestamp() - 60, "truncated": False,
            "pages": [{"items": [{"number": 7, "updated_at": "2026-12-19T12:00:00Z", "milestone": {"title": "0.5"},
                                  "labels": [{"name": "tooling"}]}]}], **change}), encoding="utf-8")

    def checkout(self, name: str, slug: str) -> Path:
        path = self.top / name
        path.mkdir()
        git(path, "init", "-q", "-b", "main")
        git(path, "remote", "add", "origin", f"https://github.com/{slug}.git")
        self.write_snapshot(slug)
        if slug == FORGE:
            self.write(path, "tools/rules/registry.toml", REGISTRY)
            self.write(path, "mise.toml", '[tools]\npython = "3.13.13"\n')
            self.write(path, "tools/rules/check_rule_drift.py", DRIFT)
            self.write(path, "tools/lane/cli_update.toml", 'log = "%h/cli.jsonl"\n[[cli]]\nname = "claude"\n'
                       'version_cmd = ["claude", "--version"]\n[[cli]]\nname = "gemini"\n')
            self.write(path, "tools/lane/lane_hooks.json", json.dumps(
                {"hooks": {"PreToolUse": [{"hooks": [{"command": "python3 x/guard.py"}]}]}}))
            self.write(path, ".claude/settings.json", "{}")
            self.write(self.home, ".claude/settings.json", "{}")
            self.write(self.home, "cli.jsonl", '{"name": "claude", "after": "2.0", "status": "updated", "ts": "w"}\n'
                       '{"name": "claude", "after": "2.1", "status": "current", "ts": "x"}\n')
        return path

    @staticmethod
    def write(root: Path, name: str, text: str) -> Path:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def commit(self, path: Path, tag: str | None = None) -> str:
        self.write(path, "log.txt", f"{tag}\n" + (path / "log.txt").read_text() if (path / "log.txt").exists() else "0\n")
        git(path, "add", "-A")
        git(path, "commit", "-q", "-m", tag or "work")
        if tag:
            git(path, "tag", tag)
        return git(path, "rev-parse", "HEAD")

    def by_hand(self, folder: str, sha: str, **change: str) -> None:
        self.write(self.root, f"{folder}/ledger.json", json.dumps(
            {"repo": FORGE, "sha": sha, "tag": folder.rpartition("-")[2], "review_date": "2026-12-01",
             "measures": [], **change}))

    def fresh_telemetry(self, when: str = "2026-12-29T11:00:00Z") -> None:
        self.write(self.top / "store", "events/a/b/llm-usage/2026-12.jsonl", json.dumps({"ts": when}) + "\n")

    def guard_programs(self, *allowed: str) -> list[str]:
        """Wrap the one subprocess function: any program not `allowed`, by its
        base name, fails the test. Version checks answer without starting."""
        started: list[str] = []
        real = measure.run

        def guarded(argv: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
            name = Path(argv[0]).name
            started.append(name)
            if name in ("claude", "codex", "gh"):
                self.assertIn(" ".join([name, *argv[1:]]), allowed)
                return subprocess.CompletedProcess(argv, 0, f"{name} 1.0\n", "")
            return real(argv, cwd)

        stub = mock.patch.object(measure, "run", guarded)
        stub.start()
        self.addCleanup(stub.stop)
        start = subprocess.Popen

        def popen(argv: list[str], *args: object, **kwargs: object) -> subprocess.Popen:
            if Path(argv[0]).name in ("claude", "codex", "gh"):  # `run` answers for them above
                started.append(f"outside run: {argv[0]}")
                raise AssertionError(started[-1])
            return start(argv, *args, **kwargs)

        direct = mock.patch.object(subprocess, "Popen", popen)
        direct.start()
        self.addCleanup(direct.stop)
        return started
