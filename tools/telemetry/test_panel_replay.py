"""harmonic-forge#1765: planted-defect panel replay -- frozen manifest (AC1),
hash refusal (AC2), probe per plant (AC3), per-arm report with lens-prefix
arms and tokens (AC4), replay repositories with no remote or history (AC5)."""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import panel_replay as pr  # noqa: E402

BODY = "\n".join(f"line {i}" for i in range(1, 81)) + "\n"


def _git(cwd, *args):
    env = {**os.environ, **pr._GIT_ENV}
    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args],
                          cwd=cwd, check=True, capture_output=True, text=True, env=env).stdout.strip()


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="replay-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.forge = self.tmp / "forge"
        self.forge.mkdir()
        _git(self.forge, "init", "-q", "-b", "main")
        (self.forge / "tools").mkdir()
        (self.forge / "tools" / "mod.py").write_text("GOOD = 1\n")
        _git(self.forge, "add", "-A")
        _git(self.forge, "commit", "-q", "-m", "base for issue 42")
        self.base = _git(self.forge, "rev-parse", "HEAD")
        (self.forge / "tools" / "new.txt").write_text(BODY)
        _git(self.forge, "add", "-A")
        _git(self.forge, "commit", "-q", "-m", "change for issue 42")
        self.head = _git(self.forge, "rev-parse", "HEAD")
        self.root = self.tmp / "root"
        self.plants = self.tmp / "plants"
        self.plants.mkdir()
        self.receipts = self.tmp / "receipts"
        self.receipts.mkdir()
        (self.receipts / "vitalharmony_harmonic-forge_42.json").write_text(json.dumps(
            {"issue": 42, "pass_history": [{"change_identity": {"merge_base_sha": self.base,
                                                                "head_sha": self.head}}]}))
        (self.receipts / "vitalharmony_harmonic-forge_7.json").write_text(json.dumps(
            {"issue": 7, "pass_history": [{"sha": "abc"}]}))

    def plant(self, probe="! grep -q 'GOOD = 1' tools/mod.py", family="claude"):
        (self.plants / "forge-42.patch").write_text(
            "--- a/tools/mod.py\n+++ b/tools/mod.py\n@@ -1 +1 @@\n-GOOD = 1\n+GOOD = 0\n")
        defects = [{"id": "d1", "file": "tools/mod.py", "line_start": 1, "line_end": 1,
                    "scenario": "flag inverted", "class": "wrong constant",
                    "planter_family": family, "probe": probe}]
        (self.plants / "forge-42.defects.json").write_text(json.dumps(defects))

    def run_cli(self, *argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = pr.main(["--root", str(self.root), *argv])
        return rc, buf.getvalue()

    def frozen(self, probe="grep -q 'GOOD = 1' tools/mod.py", family="claude"):
        self.plant(probe, family)
        self.run_cli("select", "--receipts", str(self.receipts), "--forge", str(self.forge))
        self.run_cli("build", "--forge", str(self.forge), "--plants", str(self.plants))
        _, out = self.run_cli("freeze", "--forge", str(self.forge), "--plants", str(self.plants))
        return out.strip().splitlines()[-1]


class SelectBuild(Fixture):
    def test_select_skips_with_reason_and_picks(self):
        rc, out = self.run_cli("select", "--receipts", str(self.receipts), "--forge", str(self.forge))
        self.assertEqual(rc, 0)
        self.assertIn("skip #7: no pass_history[0].change_identity", out)
        sel = json.loads((self.root / "selection.json").read_text())
        self.assertEqual([d["issue"] for d in sel["diffs"]], [42])
        self.assertTrue((self.root / "forge-42" / "original.diff").is_file())

    def test_build_has_no_remote(self):
        self.plant()
        self.run_cli("select", "--receipts", str(self.receipts), "--forge", str(self.forge))
        self.run_cli("build", "--forge", str(self.forge), "--plants", str(self.plants))
        repo = self.root / "forge-42" / "repo"
        self.assertEqual(_git(repo, "remote"), "")
        log = _git(repo, "log", "--format=%s %an").splitlines()
        self.assertEqual(log, ["change replay", "base replay"])
        self.assertNotIn("42", _git(repo, "log", "--format=%B"))
        self.assertEqual((repo / "tools" / "mod.py").read_text(), "GOOD = 0\n")

    def test_build_never_overwrites(self):
        self.plant()
        self.run_cli("select", "--receipts", str(self.receipts), "--forge", str(self.forge))
        self.run_cli("build", "--forge", str(self.forge), "--plants", str(self.plants))
        with self.assertRaises(SystemExit):
            self.run_cli("build", "--forge", str(self.forge), "--plants", str(self.plants))

    def test_root_inside_checkout_refused(self):
        with self.assertRaises(SystemExit):
            pr.require_root(self.forge / "replay")

    def test_root_through_symlink_into_checkout_refused(self):
        link = self.tmp / "link"
        link.symlink_to(self.forge / "tools", target_is_directory=True)
        with self.assertRaises(SystemExit):
            pr.require_root(link / "replay")


class Freeze(Fixture):
    def test_freeze_refuses_inert_defect(self):
        self.plant(probe="true")
        self.run_cli("select", "--receipts", str(self.receipts), "--forge", str(self.forge))
        self.run_cli("build", "--forge", str(self.forge), "--plants", str(self.plants))
        with self.assertRaises(SystemExit):
            self.run_cli("freeze", "--forge", str(self.forge), "--plants", str(self.plants))
        self.assertFalse((self.root / "manifest.json").exists())

    def test_freeze_refuses_probe_failing_on_original(self):
        self.plant(probe="false")
        self.run_cli("select", "--receipts", str(self.receipts), "--forge", str(self.forge))
        self.run_cli("build", "--forge", str(self.forge), "--plants", str(self.plants))
        with self.assertRaises(SystemExit):
            self.run_cli("freeze", "--forge", str(self.forge), "--plants", str(self.plants))

    def test_probe_home_is_redirected(self):
        self.plant(probe='test "$HOME" != "' + str(Path.home()) + '" && grep -q "GOOD = 1" tools/mod.py')
        digest = self.frozen(probe=json.loads((self.plants / "forge-42.defects.json").read_text())[0]["probe"])
        self.assertEqual(len(digest), 64)

    def test_freeze_records_tree(self):
        digest = self.frozen()
        manifest = json.loads((self.root / "manifest.json").read_text())
        repo = self.root / "forge-42" / "repo"
        self.assertEqual(manifest["diffs"][0]["replay_tree"], _git(repo, "rev-parse", "HEAD^{tree}"))
        self.assertEqual(pr.manifest_hash(self.root / "manifest.json"), digest)


class Score(Fixture):
    def outputs(self, per_source, voided=()):
        out = self.tmp / "outputs"
        (out / "forge-42").mkdir(parents=True, exist_ok=True)
        (out / "forge-42" / "voided.json").write_text(json.dumps(list(voided)))
        for source, findings in per_source.items():
            if source == "code_review":
                (out / "forge-42" / "code-review.txt").write_text(findings)
            else:
                (out / "forge-42" / f"{source}.json").write_text(json.dumps(findings))
        return out

    def test_score_refuses_changed_manifest(self):
        digest = self.frozen()
        out = self.outputs({"lens1": []})
        path = self.root / "manifest.json"
        doc = json.loads(path.read_text())
        doc["scoring_rule"]["window_lines"] = 500
        path.write_text(json.dumps(doc, indent=1, sort_keys=True))
        with self.assertRaises(SystemExit):
            self.run_cli("score", "--expect", digest, "--outputs", str(out))

    def test_score_refuses_changed_tree(self):
        digest = self.frozen()
        repo = self.root / "forge-42" / "repo"
        (repo / "tools" / "mod.py").write_text("GOOD = 2\n")
        _git(repo, "commit", "-qam", "drift")
        with self.assertRaises(SystemExit):
            self.run_cli("score", "--expect", digest, "--outputs", str(self.outputs({})))

    def test_catch_window_and_scenario(self):
        d = [{"id": "d1", "file": "a.py", "line_start": 20, "line_end": 22}]
        self.assertEqual(pr.match({"anchor": "a.py:31", "scenario": "x"}, d), ("catch", "d1"))
        self.assertEqual(pr.match({"anchor": "a.py:33", "scenario": "x"}, d), ("hand", "d1"))
        self.assertEqual(pr.match({"anchor": "a.py:21", "scenario": ""}, d), ("hand", "d1"))
        self.assertEqual(pr.match({"anchor": "b.py:21", "scenario": "x"}, d), ("none", None))

    def test_anchor_forms_match(self):
        d = [{"id": "d1", "file": "tools/a.py", "line_start": 20, "line_end": 22}]
        for anchor in ("/home/u/r/forge-1/repo/tools/a.py:21", "`tools/a.py:21`", "./tools/a.py:21"):
            self.assertEqual(pr.match({"anchor": anchor, "scenario": "x"}, d), ("catch", "d1"), anchor)
        self.assertEqual(pr.match({"anchor": "xtools/a.py:21", "scenario": "x"}, d), ("none", None))

    def test_prose_in_window_goes_to_hand_list(self):
        d = [{"id": "d1", "file": "a.py", "line_start": 1, "line_end": 1}]
        rule = {"anchor_regex": pr.CODE_REVIEW_ANCHOR, "min_words": 5}
        found = pr.code_review_findings("No issues found at a.py:1 after careful review.", rule)
        self.assertEqual(pr.match(found[0], d), ("hand", "d1"))

    def test_score_uses_manifest_window(self):
        hit = [{"anchor": "tools/mod.py:9", "scenario": "inverted flag"}]
        digest = self.frozen()
        out = self.outputs({"lens1": hit})
        self.run_cli("score", "--expect", digest, "--outputs", str(out))
        self.assertEqual(json.loads((out / "score.json").read_text())["per_diff"]["forge-42"]["lens1"]["caught"], ["d1"])
        saved = pr.WINDOW
        pr.WINDOW = 0
        try:
            self.run_cli("score", "--expect", digest, "--outputs", str(out))
        finally:
            pr.WINDOW = saved
        self.assertEqual(json.loads((out / "score.json").read_text())["per_diff"]["forge-42"]["lens1"]["caught"], ["d1"])

    def test_score_refuses_missing_or_unknown_voided(self):
        digest = self.frozen()
        out = self.outputs({"lens1": []}, voided=["code-review"])
        with self.assertRaises(SystemExit):
            self.run_cli("score", "--expect", digest, "--outputs", str(out))
        (out / "forge-42" / "voided.json").unlink()
        with self.assertRaises(SystemExit):
            self.run_cli("score", "--expect", digest, "--outputs", str(out))

    def test_missing_baseline_is_undecidable(self):
        hit = [{"anchor": "tools/mod.py:1", "scenario": "inverted flag"}]
        digest = self.frozen()
        out = self.outputs({"lens1": [], "lens2": [], "lens3": [], "lens4": hit, "lens5": []})
        self.run_cli("score", "--expect", digest, "--outputs", str(out))
        _, text = self.run_cli("report", "--expect", digest, "--outputs", str(out))
        self.assertIn("undecidable: forge-42 xf not run", text)
        self.assertNotIn("met)", text)

    def test_arms_are_lens_prefixes(self):
        hit = [{"anchor": "tools/mod.py:1", "scenario": "inverted flag", "mechanism": "m"}]
        digest = self.frozen()
        out = self.outputs({"lens1": [], "lens2": [], "lens3": [], "lens4": hit, "lens5": [], "xf": []})
        self.run_cli("score", "--expect", digest, "--outputs", str(out))
        table = pr.arms(json.loads((out / "score.json").read_text()))
        self.assertEqual(table["lens1"], set())
        self.assertEqual(table["lenses1-3"], set())
        self.assertEqual(table["lenses1-5"], {("forge-42", "d1")})
        self.assertEqual(table["lenses4-5"] - table["lenses1-3+xf"], {("forge-42", "d1")})

    def test_report_counts_tokens_and_planter(self):
        hit = [{"anchor": "tools/mod.py:1", "scenario": "inverted flag"}]
        digest = self.frozen(family="codex")
        out = self.outputs({"lens1": hit, "lens2": [], "lens3": [], "lens4": [], "lens5": [], "xf": [],
                            "code_review": "tools/mod.py:1 the flag is inverted so every call fails"})
        (out / "forge-42" / "tokens.json").write_text(json.dumps(
            {"lens1": 100, "lens2": 50, "lens3": 50, "lens4": 1, "lens5": 1, "xf": "unavailable",
             "code_review": 7}))
        self.run_cli("score", "--expect", digest, "--outputs", str(out))
        _, text = self.run_cli("report", "--expect", digest, "--outputs", str(out))
        self.assertIn("| lens1 | 1/1 | 0 | 1 | 100 |", text)
        self.assertIn("| lens1+xf | 1/1 | 0 | 1 | unavailable |", text)
        self.assertIn("| lenses1-3 | 1/1 | 0 | 1 | 200 |", text)
        self.assertIn("| code_review | 0/1 | 0 | 0 | 7 |", text)
        self.assertIn("directional only", text)
        self.assertIn("Lenses 4-5 unique catches over lenses 1-3 + cross-family: 0", text)
        self.assertIn("undecidable: 1 hand-list item(s) open", text)

    def test_voided_run_scores_nothing(self):
        hit = [{"anchor": "tools/mod.py:1", "scenario": "inverted flag"}]
        digest = self.frozen()
        out = self.outputs({"lens1": hit}, voided=["lens1"])
        self.run_cli("score", "--expect", digest, "--outputs", str(out))
        doc = json.loads((out / "score.json").read_text())
        self.assertEqual(doc["per_diff"]["forge-42"]["lens1"], {"status": "voided"})


class Transcript(unittest.TestCase):
    def event(self, **inp):
        return json.dumps({"type": "assistant",
                           "message": {"content": [{"type": "tool_use", "name": "Bash", "input": inp}]}})

    def test_flags_outside_paths_and_gh(self):
        repo = Path("/r/forge-1/repo")
        self.assertEqual(pr.transcript_violations([self.event(command="cat /r/forge-1/repo/a.py")], repo), [])
        self.assertTrue(pr.transcript_violations([self.event(command="git -C /home/x/forge log")], repo))
        self.assertTrue(pr.transcript_violations([self.event(command="gh issue view 1")], repo))
        self.assertTrue(pr.transcript_violations([self.event(command="cat ../../x")], repo))
        self.assertTrue(pr.transcript_violations([self.event(file_path="~/notes")], repo))
        for cmd in ("cat ../original.diff", "cd .. && cat original.diff", "cat $HOME/x", "git -C ${HOME}/f log",
                    "cd / && cat home/u/x", 'bash -c "gh issue view 1"', "x=1;gh api user"):
            self.assertTrue(pr.transcript_violations([self.event(command=cmd)], repo), cmd)
        self.assertEqual(pr.transcript_violations([self.event(command="ls a..b; grep high x")], repo), [])

    def test_unreadable_transcript_voids(self):
        repo = Path("/r/forge-1/repo")
        self.assertTrue(pr.transcript_violations([], repo))
        self.assertTrue(pr.transcript_violations(["not json"], repo))
        self.assertTrue(pr.transcript_violations([json.dumps({"type": "item.completed", "item": {}})], repo))


if __name__ == "__main__":
    unittest.main()
