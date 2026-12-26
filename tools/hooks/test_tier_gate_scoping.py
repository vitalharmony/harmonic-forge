#!/usr/bin/env python3
"""The Tier gate, the Tier trigger check and the shorthand fetch read
`projects.toml` (harmonic-forge#1598). TC numbers are the design amendment's.

The gate builds its hints at import, so each scratch-manifest case runs in a
fresh interpreter with `FORGE_PROJECTS_MANIFEST` at the scratch file.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "onboard")]

import expand_lane_shorthand as els  # noqa: E402
import model_tier_gate as gate  # noqa: E402
import tier_model_trigger_check as trigger  # noqa: E402

LOW, HIGH = "claude-sonnet-5", "claude-opus-5"
PRELUDE = f"""
import io, json, os, sys
from contextlib import redirect_stdout
from unittest import mock
sys.path[:0] = [{str(HERE)!r}]
import model_tier_gate as g
calls = []
def read(repo, issue, number, owner, **kw):
    calls.append([repo, issue, number, owner])
    return "deep", None
g.read_tier = read
def write(path, model):
    payload = {{"tool_name": "Write", "cwd": "/", "tool_input": {{"file_path": path}}}}
    out = io.StringIO()
    with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), redirect_stdout(out), \\
            mock.patch.object(g.session_model, "current_model", return_value=model):
        try:
            g._main()
        except SystemExit:
            pass
    return out.getvalue()
"""


def entry(name: str, prefix: str, repo: str, path: Path, number: str, *,
          account: str = "acme", owner: str = "acme") -> str:
    return (f'[[project]]\nname = "{name}"\nprefix = "{prefix}"\nrepo = "{repo}"\n'
            f'account = "{account}"\nboard_owner = "{owner}"\nboard_number = "{number}"\n'
            f'path = "{path}"\n')


class Scratch(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.manifest = self.root / "projects.toml"
        self.manifest.write_text(
            entry("app", "Z", "acme/app", self.root / "app", "7")
            + entry("MyTool", "Q", "acme/tool", self.root / "My Tool", "8")
            + entry("odd", "X", "acme/odd", self.root / "odd", "9", owner="else")
            + entry("foreign", "W", "other/foreign", self.root / "foreign", "5",
                    account="someone", owner="someone"), encoding="utf-8")

    def checkout(self, name: str, branch: str, origin: str | None = None,
                 mise: str | None = None) -> str:
        path = self.root / "checkouts" / name
        path.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", branch, str(path)], check=True)
        if origin:
            subprocess.run(["git", "-C", str(path), "remote", "add", "origin",
                            f"https://github.com/{origin}.git"], check=True)
        if mise:
            (path / "mise.toml").write_text(mise, encoding="utf-8")
        return str(path)

    def probe(self, code: str, first: str = ""):
        """The JSON `code` leaves in `out`, from a fresh interpreter that runs `first` first."""
        env = {k: v for k, v in os.environ.items() if not k.startswith(("LANE", "GH_"))}
        env.update(FORGE_PROJECTS_MANIFEST=str(self.manifest), HARMONIC_FORGE_TESTING="1",
                   HARMONIC_FORGE_TELEMETRY_STORE=str(self.root / "store"))
        done = subprocess.run([sys.executable, "-B", "-c", first + PRELUDE + code + "\nprint(json.dumps(out))"],
                              env=env, capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout.strip().splitlines()[-1])

    def tier_reads(self, path: str):
        return self.probe(f"t = g.resolve_issue_target({path!r})\n"
                          f"tier = g.resolve_tier({path!r}, *t)\nout = [t, tier, calls]")


class AnAdopterCheckout(Scratch):
    def test_tc1_origin_names_the_board_when_there_is_no_mise_toml(self) -> None:
        path = self.checkout("work", "feat/12-thing", "acme/app")
        self.assertEqual(self.tier_reads(path), [[12, None], "deep", [["acme/app", 12, "7", "acme"]]])
        denied = self.probe(f"out = [write({path!r} + '/x.py', m) for m in ({LOW!r}, {HIGH!r})]")
        self.assertIn('"deny"', denied[0])
        self.assertEqual(denied[1], "")

    def test_tc13_a_checkout_of_a_repo_that_is_not_home_keeps_its_answer(self) -> None:
        path = self.checkout("work", "feat/12-thing", "other/foreign")
        self.assertEqual(self.tier_reads(path), [[12, None], None, []])

    def test_tc16_mise_toml_wins_over_origin(self) -> None:
        path = self.checkout("work", "feat/12-thing", "acme/tool", mise=(
            '[env]\nGH_REPO = "acme/app"\nGH_PROJECT_OWNER = "acme"\nGH_PROJECT_NUMBER = "7"\n'))
        self.assertEqual(self.tier_reads(path)[2], [["acme/app", 12, "7", "acme"]])

    def test_half_a_mise_toml_is_never_mixed_with_origin(self) -> None:
        for name, half in (("board", 'GH_PROJECT_OWNER = "acme"\nGH_PROJECT_NUMBER = "7"\n'),
                           ("repo", 'GH_REPO = "acme/app"\n')):
            with self.subTest(only=name):
                path = self.checkout(name, "feat/12-thing", "acme/tool", mise="[env]\n" + half)
                self.assertEqual(self.tier_reads(path)[2], [["acme/tool", 12, "8", "acme"]])

    def test_a_branch_hint_names_the_repo_whatever_the_letter_case_of_its_name(self) -> None:
        for branch, want in (("feat/app-12-x", "acme/app"), ("feat/z12-x", "acme/app"),
                             ("lane2/mytool-12-x", "acme/tool"), ("feat/q-12-x", "acme/tool")):
            with self.subTest(branch=branch):
                path = self.checkout(branch.replace("/", "_"), branch)
                self.assertEqual(self.tier_reads(path)[2][0][0], want)

    def test_an_uppercase_letter_is_no_hint(self) -> None:
        path = self.checkout("work", "feat/Z12-x", "acme/tool")
        self.assertEqual(self.tier_reads(path)[2], [["acme/tool", 12, "8", "acme"]])


class WorktreeFolders(Scratch):
    def test_tc2_the_folder_name_decides_under_any_parent(self) -> None:
        targets = {"/srv/app-12-impl": [12, "app"], "/var/tmp/app-12-impl": [12, "app"],
                   "/srv/a\nb/app-12-impl": [12, "app"], "/srv/app-12b-impl": [12, "app"],
                   "/srv/APP-12-impl": [12, "app"], "/srv/My Tool-12-impl": [12, "mytool"],
                   "/srv/xapp-12-impl": None, "/srv/mytool-12-impl": None,
                   "/srv/odd-12-impl": None, "/srv/foreign-12-impl": None}
        self.assertEqual(self.probe(f"out = {{p: g.resolve_issue_target(p) for p in {list(targets)!r}}}"),
                         targets)

    def test_a_folder_match_reaches_its_projects_board(self) -> None:
        """`MyTool`: the hint must be the lowercase key, or the lookup misses."""
        self.assertEqual(self.probe("out = [g.resolve_tier('/srv/My Tool-12-impl', 12, 'mytool'), calls]"),
                         ["deep", [["acme/tool", 12, "8", "acme"]]])


class AnUnreadableManifest(Scratch):
    def test_tc4_every_target_fails_closed_and_a_high_model_passes(self) -> None:
        paths = [self.checkout(f"c{n}", branch) for n, branch in enumerate(
            ("lane2/hrse-1099-x", "feat/harmonic-forge-12-x", "feat/12-x"))]
        paths.append(self.checkout("any-12-impl", "main"))
        good = self.manifest.read_text(encoding="utf-8")
        for name, data in (("missing", None), ("not UTF-8", b"\xff\xfe\x00"), ("syntax", b"[[project\n"),
                           ("wrong type", good.replace(f'path = "{self.root / "app"}"', "path = 5").encode()),
                           ("wrong owner", good.replace('board_owner = "acme"', "board_owner = 5").encode()),
                           ("wrong board", good.replace('board_number = "7"', "board_number = 0").encode())):
            with self.subTest(manifest=name):
                self.manifest.unlink(missing_ok=True)
                if data is not None:
                    self.manifest.write_bytes(data)
                low, high, reads = self.probe(
                    f"paths = {paths!r}\nout = [[write(p + '/x.py', m) for p in paths] "
                    f"for m in ({LOW!r}, {HIGH!r})] + [calls]")
                for path, text in zip(paths, low):
                    self.assertIn("Tier lookup failed", text, path)
                self.assertEqual(high, [""] * len(paths))
                self.assertEqual(reads, [])

    def test_tc11_tc15_the_trigger_check_blocks_a_low_tier_model(self) -> None:
        self.manifest.unlink()
        out = self.probe(
            "import tier_model_trigger_check as t\n"
            "tier, error = t.lookup_tier('acme/app', 12, t._boards())\n"
            f"run = lambda m: t.run({{'prompt': 'Plan H1830', 'cwd': '/'}}, env={{'LANE': '2'}}, model=m)\n"
            f"out = [tier is g.LOOKUP_FAILED, error, run({LOW!r}), run({HIGH!r})]")
        self.assertEqual(out[:2], [True, "projects.toml cannot be read"])
        self.assertEqual(out[2]["decision"], "block")
        self.assertNotIn("decision", out[3])

    def test_a_manifest_that_goes_after_the_first_read_changes_no_answer(self) -> None:
        path = self.checkout("work", "feat/12-thing", "Acme/App")
        out = self.probe(
            "import tier_model_trigger_check as t\n"
            "os.unlink(os.environ['FORGE_PROJECTS_MANIFEST'])\n"
            f"out = [g.resolve_issue_target('/srv/app-12-impl'), g.resolve_tier({path!r}, 12), "
            "t.lookup_tier('acme/app', 12, t._boards())[0], calls]")
        self.assertEqual(out, [[12, "app"], "deep", "deep", [["acme/app", 12, "7", "acme"]] * 2])

    def test_a_manifest_module_that_cannot_import_blocks_and_still_expands(self) -> None:
        out = self.probe(
            "import tier_model_trigger_check as t, expand_lane_shorthand as e\n"
            f"run = lambda m: t.run({{'prompt': 'Implement H1830', 'cwd': '/'}}, env={{'LANE': '2'}}, model=m)\n"
            "text = io.StringIO()\n"
            "with mock.patch.object(sys, 'stdin', io.StringIO(json.dumps({'prompt': 'EOQ L2D H1830'}))), \\\n"
            "        redirect_stdout(text):\n"
            "    e.main()\n"
            f"out = [g.HINTS, run({LOW!r}), run({HIGH!r}), text.getvalue()]",
            first="import sys; sys.modules['manifest'] = None\n")
        self.assertIsNone(out[0])
        self.assertEqual(out[1]["decision"], "block")
        self.assertNotIn("decision", out[2])
        self.assertIn("#1830]", out[3])


class TheLiveManifest(unittest.TestCase):
    PROMPT = "H11 F12 I13 O14 K15 Y16 D17 P18"

    def test_tc3_the_hints_are_the_home_repos(self) -> None:
        self.assertEqual(set(gate.HINTED_TARGETS), {"hrse", "h", "harmonic-forge", "f",
                                                    "cymagraph-infra", "i", "openclaw-projects", "o"})

    def test_tc6_only_home_repos_are_fetched(self) -> None:
        fetched: list[str] = []

        def fetch(_repo, number):
            fetched.append(number)
            return "x"

        with mock.patch.object(els.manifest_overlay, "_REFUSED", None), \
                mock.patch.object(els, "fetch_issue_context", side_effect=fetch), \
                mock.patch.object(els, "_MAX_LIVE_FETCHES", 20), \
                mock.patch.object(els.sys, "stdin", mock.Mock(read=lambda: json.dumps({"prompt": self.PROMPT}))), \
                mock.patch.object(els, "record_attribution"), mock.patch.object(els, "record_attention"), \
                mock.patch("builtins.print"):
            els.main()
        self.assertEqual(sorted(fetched), ["11", "12", "13", "14"])

    def test_tc14_a_repo_that_is_not_fetched_keeps_its_tier_check(self) -> None:
        out = trigger.run({"prompt": "Implement P18", "cwd": "/"}, env={"LANE": "2"},
                          lookup=lambda _repo, _number: ("deep", None), model=LOW)
        self.assertEqual(out["decision"], "block")

    def test_a_reference_on_another_account_is_not_in_the_list(self) -> None:
        """main() filters again, so only the list itself shows this rule."""
        doc = els.DOC_PATH.read_text(encoding="utf-8")
        with mock.patch("manifest_scope.forge_project", return_value=gate.HINTS["f"]):
            numbers = {number for _repo, number in els.collect_live_issue_refs(self.PROMPT, doc)}
        self.assertEqual(numbers, {"11", "12", "13", "14", "18"})

    def test_no_reference_is_dropped_when_forge_cannot_be_told(self) -> None:
        doc = els.DOC_PATH.read_text(encoding="utf-8")
        with mock.patch("manifest_scope.forge_project", return_value=None):
            numbers = {number for _repo, number in els.collect_live_issue_refs(self.PROMPT, doc)}
        self.assertEqual(numbers, {str(n) for n in range(11, 19)})


if __name__ == "__main__":
    unittest.main()
