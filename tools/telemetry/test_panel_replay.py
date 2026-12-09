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
        self.plants = self.root / "plants"
        (self.plants / "forge-42").mkdir(parents=True)
        self.receipts = self.tmp / "receipts"
        self.receipts.mkdir()
        (self.receipts / "vitalharmony_harmonic-forge_42.json").write_text(json.dumps(
            {"issue": 42, "pass_history": [{"change_identity": {"merge_base_sha": self.base,
                                                                "head_sha": self.head}}]}))
        (self.receipts / "vitalharmony_harmonic-forge_7.json").write_text(json.dumps(
            {"issue": 7, "pass_history": [{"sha": "abc"}]}))

    def plant(self, probe="! grep -q 'GOOD = 1' tools/mod.py", family="claude"):
        (self.plants / "forge-42" / "d1.patch").write_text(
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
    def outputs(self, per_source):
        out = self.tmp / "outputs"
        (out / "forge-42").mkdir(parents=True, exist_ok=True)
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


class Reforge(Fixture):
    """The sticky-wicket reforge (issuecomment-7537068250): isolation by
    construction and the five converging patches."""

    def prepare(self):
        self.run_cli("select", "--receipts", str(self.receipts), "--forge", str(self.forge))
        self.run_cli("build", "--forge", str(self.forge), "--plants", str(self.plants))

    def freeze(self):
        return self.run_cli("freeze", "--forge", str(self.forge), "--plants", str(self.plants))

    def test_inert_plant_refused_with_a_second_real_plant_present(self):
        # AC3: d2's probe fails on the full planted tree only because d1 broke
        # mod.py; on the original plus d2's own patch it passes, so it is inert.
        self.plant(probe="grep -q 'GOOD = 1' tools/mod.py")
        (self.plants / "forge-42" / "d2.patch").write_text(
            "--- a/tools/new.txt\n+++ b/tools/new.txt\n@@ -1,2 +1,2 @@\n-line 1\n+line one\n line 2\n")
        defects = json.loads((self.plants / "forge-42.defects.json").read_text())
        defects.append({**defects[0], "id": "d2", "file": "tools/new.txt"})
        (self.plants / "forge-42.defects.json").write_text(json.dumps(defects))
        self.prepare()
        buf = io.StringIO()
        with redirect_stdout(buf), self.assertRaises(SystemExit):
            pr.main(["--root", str(self.root), "freeze", "--forge", str(self.forge),
                     "--plants", str(self.plants)])
        self.assertIn("d2: probe passes on the original plus its own patch tree", buf.getvalue())
        self.assertNotIn("d1:", buf.getvalue())
        self.assertFalse((self.root / "manifest.json").exists())

    def test_freeze_deletes_original_and_verify_refuses_its_return(self):
        digest = self.frozen()
        d = self.root / "forge-42"
        self.assertFalse((d / "original.diff").exists())
        self.assertFalse((d / "original-tree").exists())
        self.run_cli("verify", "--expect", digest)
        (d / "original.diff").write_text("x")
        with self.assertRaises(SystemExit):
            self.run_cli("verify", "--expect", digest)
        (d / "original.diff").unlink()
        (d / "original-tree").mkdir()
        with self.assertRaises(SystemExit):
            self.run_cli("verify", "--expect", digest)

    def test_settings_are_recorded_and_checked(self):
        digest = self.frozen()
        d = self.root / "forge-42"
        settings = json.loads((d / pr.SETTINGS_NAME).read_text())
        manifest = json.loads((self.root / "manifest.json").read_text())
        self.assertEqual(manifest["diffs"][0]["review_settings_sha256"], pr.manifest_hash(d / pr.SETTINGS_NAME))
        sandbox = settings["sandbox"]
        self.assertTrue(sandbox["enabled"] and sandbox["failIfUnavailable"])
        self.assertFalse(sandbox["allowUnsandboxedCommands"])
        self.assertIn(str((d / "repo").resolve()), sandbox["filesystem"]["allowRead"])
        self.assertNotIn(str(self.root), sandbox["filesystem"]["allowRead"])
        self.assertTrue(settings["permissions"]["blockReadsOutsideWorkingDirectories"])
        for rule in ("WebFetch", "WebSearch", "Bash(gh:*)"):
            self.assertIn(rule, settings["permissions"]["deny"])
        self.assertTrue(settings["disableAllHooks"])
        self.assertFalse(settings["autoMemoryEnabled"])
        (d / pr.SETTINGS_NAME).write_text(json.dumps({**settings, "disableAllHooks": False}))
        with self.assertRaises(SystemExit):
            self.run_cli("verify", "--expect", digest)

    def test_user_memory_dir_is_redirected_and_denied(self):
        user = self.tmp / "user-settings.json"
        mem = self.tmp / "operator-memory"
        user.write_text(json.dumps({"autoMemoryDirectory": str(mem)}))
        repo = self.tmp / "d" / "repo"
        repo.mkdir(parents=True)
        settings = pr.review_settings(repo, user)
        self.assertEqual(settings["autoMemoryDirectory"], str(self.tmp / "d" / pr.EMPTY_MEMORY))
        self.assertIn(f"Read(/{mem}/**)", settings["permissions"]["deny"])
        self.assertIn(f"Read(/{Path.home()}/.claude/projects/**)", settings["permissions"]["deny"])
        digest = self.frozen()
        memory = self.root / "forge-42" / pr.EMPTY_MEMORY
        self.assertEqual(list(memory.iterdir()), [])
        self.run_cli("verify", "--expect", digest)
        (memory / "MEMORY.md").write_text("x")
        with self.assertRaises(SystemExit):
            self.run_cli("verify", "--expect", digest)

    def test_plants_outside_root_refused(self):
        self.plant()
        outside = self.tmp / "plants-outside"
        shutil.copytree(self.plants, outside)
        self.run_cli("select", "--receipts", str(self.receipts), "--forge", str(self.forge))
        with self.assertRaises(SystemExit):
            self.run_cli("build", "--forge", str(self.forge), "--plants", str(outside))
        self.run_cli("build", "--forge", str(self.forge), "--plants", str(self.plants))
        with self.assertRaises(SystemExit):
            self.run_cli("freeze", "--forge", str(self.forge), "--plants", str(outside))
        self.assertFalse((self.root / "manifest.json").exists())

    def test_unresolved_anchor_goes_to_hand_list(self):
        d = [{"id": "d1", "file": "tools/a.py", "line_start": 20, "line_end": 22}]
        self.assertEqual(pr.match({"anchor": "the whole module", "scenario": "x"}, d), ("hand", None))
        self.assertEqual(pr.match({"anchor": 7, "scenario": "x"}, d), ("hand", None))
        self.assertEqual(pr.match({"anchor": "a.py:21", "scenario": "x"}, d), ("hand", "d1"))
        self.assertEqual(pr.match({"anchor": "telemetry/x.py:3", "scenario": "x"}, d,
                                  files=["tools/telemetry/x.py"]), ("hand", None))
        self.assertEqual(pr.match({"anchor": "other.py:3", "scenario": "x"}, d,
                                  files=["tools/telemetry/x.py"]), ("none", None))

    def test_hand_verdict_must_be_a_defect_id_or_miss(self):
        digest = self.frozen()
        out = self.tmp / "outputs"
        (out / "forge-42").mkdir(parents=True)
        (out / "forge-42" / "lens1.json").write_text(json.dumps([{"anchor": "mod.py:1", "scenario": "x"}]))
        self.run_cli("score", "--expect", digest, "--outputs", str(out))
        hid = json.loads((out / "score.json").read_text())["hand_list"][0]["hand_id"]
        for bad in (None, 1, "d9", ""):
            (out / "hand_verdicts.json").write_text(json.dumps({hid: bad}))
            with self.assertRaises(SystemExit, msg=repr(bad)):
                self.run_cli("score", "--expect", digest, "--outputs", str(out))
        (out / "hand_verdicts.json").write_text(json.dumps({hid: "miss"}))
        self.run_cli("score", "--expect", digest, "--outputs", str(out))
        doc = json.loads((out / "score.json").read_text())
        self.assertEqual((doc["per_diff"]["forge-42"]["lens1"]["caught"], doc["hand_list"]), ([], []))
        (out / "hand_verdicts.json").write_text(json.dumps({hid: "d1"}))
        self.run_cli("score", "--expect", digest, "--outputs", str(out))
        self.assertEqual(json.loads((out / "score.json").read_text())["per_diff"]["forge-42"]["lens1"]["caught"],
                         ["d1"])

    def test_duplicate_ids_refused(self):
        base = {"file": "f", "line_start": 1, "line_end": 1, "scenario": "s", "class": "c",
                "planter_family": "claude", "probe": "true"}
        problems = pr.check_defects([{**base, "id": "d1"}, {**base, "id": "d1"}], Path("/o"), Path("/p"),
                                    Path("/s"), probe=lambda *a: 1 if a[1] == Path("/p") else 0)
        self.assertIn("d1: duplicate defect id", problems)

    def test_timeout_refused_on_either_tree(self):
        base = {"id": "d1", "file": "f", "line_start": 1, "line_end": 1, "scenario": "s", "class": "c",
                "planter_family": "claude", "probe": "sleep"}
        for timed_out in (Path("/o"), Path("/p")):
            def probe(cmd, tree, scratch, t=timed_out):
                if tree == t:
                    return pr.PROBE_TIMEOUT
                return 0 if tree == Path("/o") else 1
            problems = pr.check_defects([base], Path("/o"), Path("/p"), Path("/s"), probe=probe)
            self.assertTrue(any("timed out" in p for p in problems), (timed_out, problems))
        self.assertEqual(pr.run_probe("sleep 5", self.forge, self.tmp, timeout=1), pr.PROBE_TIMEOUT)

    def test_report_names_isolation(self):
        digest = self.frozen()
        out = self.tmp / "outputs"
        (out / "forge-42").mkdir(parents=True)
        self.run_cli("score", "--expect", digest, "--outputs", str(out))
        _, text = self.run_cli("report", "--expect", digest, "--outputs", str(out))
        manifest = json.loads((self.root / "manifest.json").read_text())
        self.assertIn(manifest["diffs"][0]["review_settings_sha256"], text)
        self.assertIn("Codex read-only sandbox; it can read manifest.json, plants/, the forge checkout", text)


class ReforgePass1(Reforge):
    """The nine survivors of reforge pass 1 (issuecomment-7540850444)."""

    def test_finding_in_two_windows_goes_to_hand_list(self):  # survivor 1
        d = [{"id": "d1", "file": "tools/a.py", "line_start": 20, "line_end": 22},
             {"id": "d2", "file": "tools/a.py", "line_start": 28, "line_end": 30}]
        self.assertEqual(pr.match({"anchor": "tools/a.py:29", "scenario": "x"}, d), ("hand", None))
        self.assertEqual(pr.match({"anchor": "tools/a.py:10", "scenario": "x"}, d), ("catch", "d1"))

    def test_freeze_refuses_repo_with_an_unlisted_plant(self):  # survivor 2
        self.plant(probe="grep -q 'GOOD = 1' tools/mod.py")
        (self.plants / "forge-42" / "d2.patch").write_text(
            "--- a/tools/new.txt\n+++ b/tools/new.txt\n@@ -1,2 +1,2 @@\n-line 1\n+line one\n line 2\n")
        defects = json.loads((self.plants / "forge-42.defects.json").read_text())
        (self.plants / "forge-42.defects.json").write_text(json.dumps(
            defects + [{**defects[0], "id": "d2", "file": "tools/new.txt", "probe": "grep -q 'line 1' tools/new.txt"}]))
        self.prepare()
        (self.plants / "forge-42.defects.json").write_text(json.dumps(defects))
        buf = io.StringIO()
        with redirect_stdout(buf), self.assertRaises(SystemExit):
            pr.main(["--root", str(self.root), "freeze", "--forge", str(self.forge),
                     "--plants", str(self.plants)])
        self.assertIn("not head plus exactly the listed plants", buf.getvalue())
        self.assertFalse((self.root / "manifest.json").exists())

    def test_select_counts_a_rename_as_delete_plus_add(self):  # survivor 3
        _git(self.forge, "mv", "tools/new.txt", "tools/moved.txt")
        _git(self.forge, "commit", "-q", "-m", "rename")
        receipt = self.receipts / "vitalharmony_harmonic-forge_42.json"
        doc = json.loads(receipt.read_text())
        doc["pass_history"][0]["change_identity"]["head_sha"] = _git(self.forge, "rev-parse", "HEAD")
        receipt.write_text(json.dumps(doc))
        pool, _ = pr.candidates(self.receipts, self.forge)
        self.assertEqual(sorted(pool[0]["files"]), ["tools/moved.txt"])
        self.assertNotIn("=>", " ".join(pool[0]["files"]))

    def test_longer_relative_path_is_another_file(self):  # survivor 4
        d = [{"id": "d1", "file": "mise.toml", "line_start": 10, "line_end": 12}]
        self.assertEqual(pr.match({"anchor": "templates/golden-path/mise.toml:11", "scenario": "x"}, d),
                         ("none", None))
        self.assertEqual(pr.match({"anchor": "/r/forge-1/repo/mise.toml:11", "scenario": "x"}, d),
                         ("catch", "d1"))

    def test_hand_list_hides_the_arm(self):  # survivor 5
        digest = self.frozen()
        out = self.tmp / "outputs"
        (out / "forge-42").mkdir(parents=True)
        (out / "forge-42" / "lens1.json").write_text(json.dumps(
            [{"anchor": "tools/mod.py", "scenario": "s", "mechanism": "m", "lens": "correctness"}]))
        (out / "forge-42" / "code-review.txt").write_text("tools/mod.py:1 the flag is inverted so calls fail")
        self.run_cli("score", "--expect", digest, "--outputs", str(out))
        for item in json.loads((out / "score.json").read_text())["hand_list"]:
            self.assertEqual(set(item["finding"]), {"anchor", "scenario"})

    def test_defect_outside_its_patch_refused(self):  # survivor 6
        self.plant()
        defects = json.loads((self.plants / "forge-42.defects.json").read_text())
        defects[0]["file"] = "tools/new.txt"
        (self.plants / "forge-42.defects.json").write_text(json.dumps(defects))
        self.prepare()
        buf = io.StringIO()
        with redirect_stdout(buf), self.assertRaises(SystemExit):
            pr.main(["--root", str(self.root), "freeze", "--forge", str(self.forge),
                     "--plants", str(self.plants)])
        self.assertIn("is not inside a hunk of its own patch", buf.getvalue())

    def test_markdown_anchor_forms_match(self):  # survivor 7
        d = [{"id": "d1", "file": "tools/mod.py", "line_start": 1, "line_end": 1}]
        for anchor in ("**tools/mod.py:1**", "[tools/mod.py:1](x)", "(tools/mod.py:1)", "<tools/mod.py:1>"):
            self.assertEqual(pr.match({"anchor": anchor, "scenario": "x"}, d), ("catch", "d1"), anchor)

    def test_report_marks_not_run_arms(self):  # survivor 8
        digest = self.frozen()
        out = self.tmp / "outputs"
        (out / "forge-42").mkdir(parents=True)
        (out / "forge-42" / "lens1.json").write_text(json.dumps(
            [{"anchor": "tools/mod.py:1", "scenario": "inverted flag"}]))
        self.run_cli("score", "--expect", digest, "--outputs", str(out))
        _, text = self.run_cli("report", "--expect", digest, "--outputs", str(out))
        self.assertIn("| lens1 | 1/1 |", text)
        self.assertIn("| lens1+xf | not run (xf) |", text)
        self.assertIn("| lenses1-5 | not run (lens2, lens3, lens4, lens5) |", text)
        self.assertIn("| code_review | not run (code_review) |", text)

    def test_unknown_planter_family_refused(self):  # survivor 9
        self.plant(probe="grep -q 'GOOD = 1' tools/mod.py", family="Codex")
        self.prepare()
        buf = io.StringIO()
        with redirect_stdout(buf), self.assertRaises(SystemExit):
            pr.main(["--root", str(self.root), "freeze", "--forge", str(self.forge),
                     "--plants", str(self.plants)])
        self.assertIn("planter_family 'Codex' is not one of", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
