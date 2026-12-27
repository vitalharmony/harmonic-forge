#!/usr/bin/env python3
"""Routing reads the home-repo rule and forge's own identity from
`projects.toml` (harmonic-forge#1598). TC numbers are the design amendment's."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import gates  # noqa: E402
from gates import Scope, evaluate  # noqa: E402
from manifest_protocol import normalize_repo  # noqa: E402

MANIFEST = "".join(
    f'[[project]]\nname = "{name}"\nprefix = "{prefix}"\nrepo = "{repo}"\naccount = "{account}"\n'
    for name, prefix, repo, account in (("app", "Z", "acme/app", "acme"),
                                        ("tools", "Q", "acme/tools", "acme"),
                                        ("other", "X", "someone/other", "acme")))
LABEL = ["tooling-exception"]


class ScratchManifest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "projects.toml"
        self.path.write_text(MANIFEST, encoding="utf-8")
        env = mock.patch.dict(os.environ, {"FORGE_PROJECTS_MANIFEST": str(self.path)})
        env.start()
        self.addCleanup(env.stop)

    def route(self, repo: str, *paths: str, forge: str | None = "acme/tools") -> tuple[int, str]:
        project = mock.Mock(repo=forge) if forge else None
        with mock.patch.object(gates.manifest_scope, "forge_project", return_value=project):
            found = evaluate(Scope(repo, {repo: list(paths)}, labels=LABEL))
        return found.path, found.gate_id

    def test_tc5_a_home_repo_is_routed_and_any_other_is_path_1(self) -> None:
        self.assertEqual(self.route("acme/app", "docs/x.md"), (2, "te-label"))
        for repo in ("acme/unlisted", "someone/other", "app", "acme/..", ""):
            with self.subTest(repo=repo):
                self.assertEqual(self.route(repo, "docs/x.md"), (1, "cross-account"))

    def test_tc5_product_folders_are_path_1_everywhere_but_forge(self) -> None:
        for folder in ("backend/x.py", "frontend/x.ts"):
            with self.subTest(folder=folder):
                self.assertEqual(self.route("acme/app", folder), (1, "product"))
                self.assertEqual(self.route("acme/tools", folder), (2, "te-label"))
                self.assertEqual(self.route("acme/tools", folder, forge=None), (1, "product"))

    def test_tc17_only_the_canonical_name_reaches_a_looser_gate(self) -> None:
        for spelling in ("git@github.com:acme/app", "https://github.com/acme/app",
                         "https://github.com/acme/app.git"):
            with self.subTest(spelling=spelling):
                self.assertEqual(normalize_repo(spelling), "acme/app")
                self.assertEqual(self.route(spelling, "docs/x.md"), (1, "cross-account"))

    def test_an_unreadable_manifest_makes_every_repo_path_1(self) -> None:
        for data in (None, b"\xff\xfe\x00", b"[[project\n"):
            with self.subTest(data=data):
                self.path.unlink(missing_ok=True)
                if data is not None:
                    self.path.write_bytes(data)
                self.assertEqual(self.route("acme/app", "docs/x.md"), (1, "cross-account"))


if __name__ == "__main__":
    unittest.main()
