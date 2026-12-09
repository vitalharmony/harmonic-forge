"""harmonic-forge#1765: planted-defect panel replay -- frozen manifest (AC1),
hash refusal (AC2), probe per plant (AC3), per-arm report with lens-prefix
arms and tokens (AC4), replay repositories with no remote or history (AC5),
and the second sticky-wicket reforge of the scoring layer
(issuecomment-7544807262): one plant per file with tool-computed lines,
exact-path matching, and freeze building and pinning the replay repository."""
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
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import panel_replay as pr  # noqa: E402

BODY = "\n".join(f"line {i}" for i in range(1, 81)) + "\n"
D1_PATCH = "--- a/tools/mod.py\n+++ b/tools/mod.py\n@@ -1 +1 @@\n-GOOD = 1\n+GOOD = 0\n"
# Inserts three lines after line 29 of tools/new.txt: new-side lines 30-32.
D2_PATCH = ("--- a/tools/new.txt\n+++ b/tools/new.txt\n@@ -29,2 +29,5 @@\n line 29\n"
            "+INSERTED a\n+INSERTED b\n+INSERTED c\n line 30\n")


def _git(cwd: Path, *args: str) -> str:
    env = {**os.environ, **pr._GIT_ENV}
    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args],
                          cwd=cwd, check=True, capture_output=True, text=True, env=env).stdout.strip()


class Fixture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="replay-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.forge = self.tmp / "forge"
        self.forge.mkdir()
        _git(self.forge, "init", "-q", "-b", "main")
        (self.forge / "tools").mkdir()
        (self.forge / "tools" / "mod.py").write_text("GOOD = 1\n")
        (self.forge / ".gitignore").write_text(".pytest_cache/\n")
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

    def plant(self, probe: str = "! grep -q 'GOOD = 1' tools/mod.py", family: str = "claude") -> None:
        (self.plants / "forge-42" / "d1.patch").write_text(D1_PATCH)
        defects = [{"id": "d1", "file": "tools/mod.py", "line_start": 1, "line_end": 1,
                    "scenario": "flag inverted", "class": "wrong constant",
                    "planter_family": family, "probe": probe}]
        (self.plants / "forge-42.defects.json").write_text(json.dumps(defects))

    def add_defect(self, ident: str, patch: str, **fields: object) -> None:
        (self.plants / "forge-42" / f"{ident}.patch").write_text(patch)
        defects = json.loads((self.plants / "forge-42.defects.json").read_text())
        defects.append({**defects[0], "id": ident, **fields})
        (self.plants / "forge-42.defects.json").write_text(json.dumps(defects))

    def run_cli(self, *argv: str) -> tuple[int, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = pr.main(["--root", str(self.root), *argv])
        return rc, buf.getvalue()

    def select(self) -> None:
        self.run_cli("select", "--receipts", str(self.receipts), "--forge", str(self.forge))

    def freeze_refused(self) -> str:
        """Run freeze, assert it refuses and writes no manifest; return its output."""
        buf = io.StringIO()
        with redirect_stdout(buf), self.assertRaises(SystemExit):
            pr.main(["--root", str(self.root), "freeze", "--forge", str(self.forge),
                     "--plants", str(self.plants)])
        self.assertFalse((self.root / "manifest.json").exists())
        return buf.getvalue()

    def frozen(self, probe: str = "grep -q 'GOOD = 1' tools/mod.py", family: str = "claude",
               planted: bool = False) -> str:
        if not planted:
            self.plant(probe, family)
        self.select()
        _, out = self.run_cli("freeze", "--forge", str(self.forge), "--plants", str(self.plants))
        return out.strip().splitlines()[-1]

    def manifest(self) -> dict:
        return json.loads((self.root / "manifest.json").read_text())

    def outputs(self, per_source: dict) -> Path:
        out = self.tmp / "outputs"
        (out / "forge-42").mkdir(parents=True, exist_ok=True)
        for source, findings in per_source.items():
            if source == "code_review":
                (out / "forge-42" / "code-review.txt").write_text(findings)
            else:
                (out / "forge-42" / f"{source}.json").write_text(json.dumps(findings))
        return out

    def scored(self, digest: str, out: Path) -> dict:
        self.run_cli("score", "--expect", digest, "--outputs", str(out))
        return json.loads((out / "score.json").read_text())


class SelectBuild(Fixture):
    def test_select_skips_with_reason_and_picks(self) -> None:
        rc, out = self.run_cli("select", "--receipts", str(self.receipts), "--forge", str(self.forge))
        self.assertEqual(rc, 0)
        self.assertIn("skip #7: no pass_history[0].change_identity", out)
        sel = json.loads((self.root / "selection.json").read_text())
        self.assertEqual([d["issue"] for d in sel["diffs"]], [42])
        self.assertTrue((self.root / "forge-42" / "original.diff").is_file())

    def test_build_has_no_remote(self) -> None:  # AC5
        self.frozen()
        repo = self.root / "forge-42" / "repo"
        self.assertEqual(_git(repo, "remote"), "")
        log = _git(repo, "log", "--format=%s %an").splitlines()
        self.assertEqual(log, ["change replay", "base replay"])
        self.assertNotIn("42", _git(repo, "log", "--format=%B"))
        self.assertEqual((repo / "tools" / "mod.py").read_text(), "GOOD = 0\n")

    def test_build_never_overwrites(self) -> None:
        self.plant()
        self.select()
        diff = json.loads((self.root / "selection.json").read_text())["diffs"][0]
        pr.build_one(self.root, self.forge, diff, self.plants)
        with self.assertRaises(SystemExit):
            pr.build_one(self.root, self.forge, diff, self.plants)

    def test_build_commits_ignored_paths_of_the_archive(self) -> None:
        (self.forge / ".pytest_cache").mkdir()
        (self.forge / ".pytest_cache" / "kept").write_text("tracked on purpose\n")
        _git(self.forge, "add", "-f", ".pytest_cache/kept")
        _git(self.forge, "commit", "-q", "-m", "force-added")
        receipt = self.receipts / "vitalharmony_harmonic-forge_42.json"
        doc = json.loads(receipt.read_text())
        doc["pass_history"][0]["change_identity"]["head_sha"] = _git(self.forge, "rev-parse", "HEAD")
        receipt.write_text(json.dumps(doc))
        digest = self.frozen()
        self.assertIn(".pytest_cache/kept", _git(self.root / "forge-42" / "repo", "ls-files"))
        self.run_cli("verify", "--expect", digest)

    def test_root_inside_checkout_refused(self) -> None:
        with self.assertRaises(SystemExit):
            pr.require_root(self.forge / "replay")

    def test_root_through_symlink_into_checkout_refused(self) -> None:
        link = self.tmp / "link"
        link.symlink_to(self.forge / "tools", target_is_directory=True)
        with self.assertRaises(SystemExit):
            pr.require_root(link / "replay")


class Freeze(Fixture):
    def test_freeze_refuses_inert_defect(self) -> None:  # AC3
        self.plant(probe="true")
        self.select()
        self.freeze_refused()

    def test_freeze_refuses_probe_failing_on_original(self) -> None:  # AC3
        self.plant(probe="false")
        self.select()
        self.freeze_refused()

    def test_probe_home_is_redirected(self) -> None:
        probe = 'test "$HOME" != "' + str(Path.home()) + '" && grep -q "GOOD = 1" tools/mod.py'
        self.assertEqual(len(self.frozen(probe=probe)), 64)

    def test_freeze_records_manifest(self) -> None:  # AC1
        digest = self.frozen()
        manifest = self.manifest()
        repo = self.root / "forge-42" / "repo"
        diff = manifest["diffs"][0]
        self.assertEqual(diff["replay_tree"], _git(repo, "rev-parse", "HEAD^{tree}"))
        self.assertEqual(diff["replay_head"], _git(repo, "rev-parse", "HEAD"))
        self.assertEqual(pr.manifest_hash(self.root / "manifest.json"), digest)
        self.assertEqual(manifest["scoring_rule"]["window_lines"], pr.WINDOW)
        self.assertEqual(manifest["thresholds"]["unique_catches"], pr.THRESHOLD_UNIQUE)
        self.assertEqual(diff["defects"][0]["id"], "d1")


class Score(Fixture):
    def test_score_refuses_changed_manifest(self) -> None:  # AC2
        digest = self.frozen()
        out = self.outputs({"lens1": []})
        path = self.root / "manifest.json"
        doc = json.loads(path.read_text())
        doc["scoring_rule"]["window_lines"] = 500
        path.write_text(json.dumps(doc, indent=1, sort_keys=True))
        with self.assertRaises(SystemExit):
            self.run_cli("score", "--expect", digest, "--outputs", str(out))

    def test_score_refuses_changed_tree(self) -> None:  # AC2 / TC5
        digest = self.frozen()
        repo = self.root / "forge-42" / "repo"
        (repo / "tools" / "mod.py").write_text("GOOD = 2\n")
        _git(repo, "commit", "-qam", "drift")
        with self.assertRaises(SystemExit):
            self.run_cli("score", "--expect", digest, "--outputs", str(self.outputs({})))

    def test_catch_window_and_scenario(self) -> None:
        d = [{"id": "d1", "file": "a.py", "line_start": 20, "line_end": 22}]
        self.assertEqual(pr.match({"anchor": "a.py:31", "scenario": "x"}, d), ("catch", "d1"))
        self.assertEqual(pr.match({"anchor": "a.py:33", "scenario": "x"}, d), ("hand", "d1"))
        self.assertEqual(pr.match({"anchor": "a.py:21", "scenario": ""}, d), ("hand", "d1"))
        self.assertEqual(pr.match({"anchor": "b.py:21", "scenario": "x"}, d), ("none", None))

    def test_prose_in_window_goes_to_hand_list(self) -> None:
        d = [{"id": "d1", "file": "a.py", "line_start": 1, "line_end": 1}]
        rule = {"anchor_regex": pr.CODE_REVIEW_ANCHOR, "min_words": 5}
        found = pr.code_review_findings("No issues found at a.py:1 after careful review.", rule)
        self.assertEqual(pr.match(found[0], d), ("hand", "d1"))

    def test_score_uses_manifest_window(self) -> None:
        digest = self.frozen()
        out = self.outputs({"lens1": [{"anchor": "tools/mod.py:9", "scenario": "inverted flag"}]})
        self.assertEqual(self.scored(digest, out)["per_diff"]["forge-42"]["lens1"]["caught"], ["d1"])
        saved = pr.WINDOW
        pr.WINDOW = 0
        try:
            self.assertEqual(self.scored(digest, out)["per_diff"]["forge-42"]["lens1"]["caught"], ["d1"])
        finally:
            pr.WINDOW = saved

    def test_missing_baseline_is_undecidable(self) -> None:
        hit = [{"anchor": "tools/mod.py:1", "scenario": "inverted flag"}]
        digest = self.frozen()
        out = self.outputs({"lens1": [], "lens2": [], "lens3": [], "lens4": hit, "lens5": []})
        self.scored(digest, out)
        _, text = self.run_cli("report", "--expect", digest, "--outputs", str(out))
        self.assertIn("undecidable: forge-42 xf not run", text)
        self.assertNotIn("met)", text)

    def test_arms_are_lens_prefixes(self) -> None:  # AC4
        hit = [{"anchor": "tools/mod.py:1", "scenario": "inverted flag", "mechanism": "m"}]
        digest = self.frozen()
        out = self.outputs({"lens1": [], "lens2": [], "lens3": [], "lens4": hit, "lens5": [], "xf": []})
        table = pr.arms(self.scored(digest, out))
        self.assertEqual(table["lens1"], set())
        self.assertEqual(table["lenses1-3"], set())
        self.assertEqual(table["lenses1-5"], {("forge-42", "d1")})
        self.assertEqual(table["lenses4-5"] - table["lenses1-3+xf"], {("forge-42", "d1")})

    def test_report_counts_tokens_and_planter(self) -> None:  # AC4
        hit = [{"anchor": "tools/mod.py:1", "scenario": "inverted flag"}]
        digest = self.frozen(family="codex")
        out = self.outputs({"lens1": hit, "lens2": [], "lens3": [], "lens4": [], "lens5": [], "xf": [],
                            "code_review": "tools/mod.py:1 the flag is inverted so every call fails"})
        (out / "forge-42" / "tokens.json").write_text(json.dumps(
            {"lens1": 100, "lens2": 50, "lens3": 50, "lens4": 1, "lens5": 1, "xf": "unavailable",
             "code_review": 7}))
        self.scored(digest, out)
        _, text = self.run_cli("report", "--expect", digest, "--outputs", str(out))
        self.assertIn("| lens1 | 1/1 | 0 | 1 | 100 |", text)
        self.assertIn("| lens1+xf | 1/1 | 0 | 1 | unavailable |", text)
        self.assertIn("| lenses1-3 | 1/1 | 0 | 1 | 200 |", text)
        self.assertIn("| code_review | 0/1 | 0 | 0 | 7 |", text)
        self.assertIn("directional only", text)
        self.assertIn("Lenses 4-5 unique catches over lenses 1-3 + cross-family: 0", text)
        self.assertIn("undecidable: 1 hand-list item(s) open", text)

    def test_report_marks_not_run_arms(self) -> None:
        digest = self.frozen()
        out = self.outputs({"lens1": [{"anchor": "tools/mod.py:1", "scenario": "inverted flag"}]})
        self.scored(digest, out)
        _, text = self.run_cli("report", "--expect", digest, "--outputs", str(out))
        self.assertIn("| lens1 | 1/1 |", text)
        self.assertIn("| lens1+xf | not run (xf) |", text)
        self.assertIn("| lenses1-5 | not run (lens2, lens3, lens4, lens5) |", text)
        self.assertIn("| code_review | not run (code_review) |", text)


class Isolation(Fixture):
    """The first reforge (isolation by construction) and its converging patches."""

    def test_inert_plant_refused_with_a_second_real_plant_present(self) -> None:  # AC3
        # d2's probe fails on the full planted tree only because d1 broke
        # mod.py; on the original plus d2's own patch it passes, so it is inert.
        self.plant(probe="grep -q 'GOOD = 1' tools/mod.py")
        self.add_defect("d2", D2_PATCH, file="tools/new.txt")
        self.select()
        out = self.freeze_refused()
        self.assertIn("d2: probe passes on the original plus its own patch tree", out)
        self.assertNotIn("d1:", out)

    def test_freeze_deletes_original_and_verify_refuses_its_return(self) -> None:  # AC6-isolation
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

    def test_settings_are_recorded_and_checked(self) -> None:
        digest = self.frozen()
        d = self.root / "forge-42"
        settings = json.loads((d / pr.SETTINGS_NAME).read_text())
        self.assertEqual(self.manifest()["diffs"][0]["review_settings_sha256"],
                         pr.manifest_hash(d / pr.SETTINGS_NAME))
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

    def test_user_memory_dir_is_redirected_and_denied(self) -> None:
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

    def test_plants_outside_root_refused(self) -> None:
        self.plant()
        outside = self.tmp / "plants-outside"
        shutil.copytree(self.plants, outside)
        self.select()
        with self.assertRaises(SystemExit):
            self.run_cli("freeze", "--forge", str(self.forge), "--plants", str(outside))
        self.assertFalse((self.root / "manifest.json").exists())

    def test_hand_verdict_must_be_a_defect_id_or_miss(self) -> None:
        digest = self.frozen()
        out = self.outputs({"lens1": [{"anchor": "mod.py:1", "scenario": "x"}]})
        hid = self.scored(digest, out)["hand_list"][0]["hand_id"]
        for bad in (None, 1, "d9", ""):
            (out / "hand_verdicts.json").write_text(json.dumps({hid: bad}))
            with self.assertRaises(SystemExit, msg=repr(bad)):
                self.run_cli("score", "--expect", digest, "--outputs", str(out))
        (out / "hand_verdicts.json").write_text(json.dumps({hid: "miss"}))
        doc = self.scored(digest, out)
        self.assertEqual((doc["per_diff"]["forge-42"]["lens1"]["caught"], doc["hand_list"]), ([], []))
        (out / "hand_verdicts.json").write_text(json.dumps({hid: "d1"}))
        self.assertEqual(self.scored(digest, out)["per_diff"]["forge-42"]["lens1"]["caught"], ["d1"])

    def test_hand_list_hides_the_arm(self) -> None:
        digest = self.frozen()
        out = self.outputs({"lens1": [{"anchor": "tools/mod.py", "scenario": "s", "mechanism": "m",
                                       "lens": "correctness"}],
                            "code_review": "tools/mod.py:1 the flag is inverted so calls fail"})
        for item in self.scored(digest, out)["hand_list"]:
            self.assertEqual(set(item["finding"]), {"anchor", "scenario"})

    def test_duplicate_ids_refused(self) -> None:
        base = {"line_start": 1, "line_end": 1, "scenario": "s", "class": "c",
                "planter_family": "claude", "probe": "true"}
        problems, _ = pr.check_defects([{**base, "id": "d1", "file": "f"}, {**base, "id": "d1", "file": "g"}],
                                       Path("/o"), Path("/p"), Path("/s"),
                                       probe=lambda *a: 1 if a[1] == Path("/p") else 0)
        self.assertIn("d1: duplicate defect id", problems)

    def test_timeout_refused_on_either_tree(self) -> None:
        base = {"id": "d1", "file": "f", "line_start": 1, "line_end": 1, "scenario": "s", "class": "c",
                "planter_family": "claude", "probe": "sleep"}
        for timed_out in (Path("/o"), Path("/p")):
            def probe(cmd: str, tree: Path, scratch: Path, t: Path = timed_out) -> int | str:
                if tree == t:
                    return pr.PROBE_TIMEOUT
                return 0 if tree == Path("/o") else 1
            problems, _ = pr.check_defects([base], Path("/o"), Path("/p"), Path("/s"), probe=probe)
            self.assertTrue(any("timed out" in p for p in problems), (timed_out, problems))
        self.assertEqual(pr.run_probe("sleep 5", self.forge, self.tmp, timeout=1), pr.PROBE_TIMEOUT)

    def test_unknown_planter_family_refused(self) -> None:
        self.plant(probe="grep -q 'GOOD = 1' tools/mod.py", family="Codex")
        self.select()
        self.assertIn("planter_family 'Codex' is not one of", self.freeze_refused())

    def test_select_counts_a_rename_as_delete_plus_add(self) -> None:
        _git(self.forge, "mv", "tools/new.txt", "tools/moved.txt")
        _git(self.forge, "commit", "-q", "-m", "rename")
        receipt = self.receipts / "vitalharmony_harmonic-forge_42.json"
        doc = json.loads(receipt.read_text())
        doc["pass_history"][0]["change_identity"]["head_sha"] = _git(self.forge, "rev-parse", "HEAD")
        receipt.write_text(json.dumps(doc))
        pool, _ = pr.candidates(self.receipts, self.forge)
        self.assertEqual(sorted(pool[0]["files"]), ["tools/moved.txt"])

    def test_report_names_isolation(self) -> None:
        digest = self.frozen()
        out = self.outputs({})
        self.scored(digest, out)
        _, text = self.run_cli("report", "--expect", digest, "--outputs", str(out))
        self.assertIn(self.manifest()["diffs"][0]["review_settings_sha256"], text)
        self.assertIn("Codex read-only sandbox; it can read manifest.json, plants/, the forge checkout", text)


class OnePlantPerFile(Fixture):
    """Reforge item 1: one plant per file, coordinates computed by the tool
    (closes reforge-pass-2 #1, panel_replay.py:385-390)."""

    def test_two_defects_in_one_file_refused(self) -> None:
        self.plant(probe="grep -q 'GOOD = 1' tools/mod.py")
        self.add_defect("d2", D2_PATCH, file="tools/mod.py", probe="! grep -q INSERTED tools/new.txt")
        self.select()
        self.assertIn("tools/mod.py: two defects in one file (one plant per file)", self.freeze_refused())

    def test_patch_touching_another_file_refused(self) -> None:
        self.plant(probe="grep -q 'GOOD = 1' tools/mod.py")
        (self.plants / "forge-42" / "d1.patch").write_text(D1_PATCH + D2_PATCH)
        self.select()
        self.assertIn("d1: its patch changes ['tools/mod.py', 'tools/new.txt'], not exactly tools/mod.py",
                      self.freeze_refused())

    def test_lines_are_computed_from_the_own_patch(self) -> None:
        # The planter's numbers are wrong (1-1); freeze records what d2's patch
        # changed (30-32) and keeps the planter's as reference only.
        self.plant(probe="grep -q 'GOOD = 1' tools/mod.py")
        self.add_defect("d2", D2_PATCH, file="tools/new.txt", probe="! grep -q INSERTED tools/new.txt")
        digest = self.frozen(planted=True)
        defects = {d["id"]: d for d in self.manifest()["diffs"][0]["defects"]}
        self.assertEqual((defects["d2"]["line_start"], defects["d2"]["line_end"]), (30, 32))
        self.assertEqual((defects["d2"]["planter_line_start"], defects["d2"]["planter_line_end"]), (1, 1))
        self.assertEqual((defects["d1"]["line_start"], defects["d1"]["line_end"]), (1, 1))
        lines = (self.root / "forge-42" / "repo" / "tools" / "new.txt").read_text().splitlines()
        self.assertEqual(lines[29:32], ["INSERTED a", "INSERTED b", "INSERTED c"])
        out = self.outputs({"lens1": [{"anchor": "tools/new.txt:44", "scenario": "inserted noise"}],
                            "lens2": [{"anchor": "tools/new.txt:1", "scenario": "inserted noise"}]})
        per = self.scored(digest, out)["per_diff"]["forge-42"]
        self.assertEqual(per["lens1"]["caught"], [])  # 44 is outside 30-32 +- 10
        self.assertEqual(per["lens2"]["caught"], [])  # the planter's line 1 is not the plant

    def test_changed_lines_of_a_deletion(self) -> None:
        a, b = self.tmp / "a", self.tmp / "b"
        a.write_text("x\ny\nz\n")
        b.write_text("x\nz\n")
        self.assertEqual(pr.changed_lines(a, b), (1, 2))
        b.write_text("x\ny\nz\n")
        self.assertIsNone(pr.changed_lines(a, b))
        self.assertIsNone(pr.changed_lines(a, self.tmp / "gone"))

    def test_own_patch_file_must_equal_the_replay_tree(self) -> None:
        original, planted = self.tmp / "o", self.tmp / "p"
        for tree, text in ((original, "GOOD = 1\n"), (planted, "GOOD = 0\nEXTRA\n")):
            (tree / "tools").mkdir(parents=True)
            (tree / "tools" / "mod.py").write_text(text)
        (self.plants / "forge-42" / "d1.patch").write_text(D1_PATCH)
        defect = {"id": "d1", "file": "tools/mod.py", "line_start": 1, "line_end": 1, "scenario": "s",
                  "class": "c", "planter_family": "claude", "probe": "p"}
        problems, spans = pr.check_defects(
            [defect], original, planted, self.tmp, patch_for=lambda i: self.plants / "forge-42" / f"{i}.patch",
            probe=lambda cmd, tree, scratch: 0 if tree == original else 1)
        self.assertEqual(spans, {"d1": [[1, 1]]})
        self.assertIn("d1: tools/mod.py after its own patch differs from the replay tree's", problems)

    def test_defect_file_must_be_plain_relative(self) -> None:
        base = {"id": "d1", "line_start": 1, "line_end": 1, "scenario": "s", "class": "c",
                "planter_family": "claude", "probe": "true"}
        for bad in ("./tools/mod.py", "/abs/mod.py", "../mod.py", "tools//mod.py", ""):
            problems, _ = pr.check_defects([{**base, "file": bad}], Path("/o"), Path("/p"), Path("/s"),
                                           probe=lambda *a: 0)
            self.assertTrue(any("not a plain repo-relative path" in p for p in problems), bad)


class Matching(Fixture):
    """Reforge item 2: normalize, then three outcomes (closes reforge-pass-2
    #2 at :608 and #3 at :661)."""
    PREFIX = "/home/u/.local/share/harmonic-forge/panel-replay/forge-1/repo/"
    D = ({"id": "d1", "file": "tools/mod.py", "line_start": 40, "line_end": 44},)

    def outcome(self, anchor: object, **kw: object) -> tuple[str, str | None]:
        return pr.match({"anchor": anchor, "scenario": "the flag is inverted"}, self.D,
                        repo_prefix=self.PREFIX, **kw)

    def test_no_spelling_of_the_defect_file_scores_none(self) -> None:
        spellings = ["a/tools/mod.py:42", "b/tools/mod.py:42", "repo/tools/mod.py:42", "./tools/mod.py:42",
                     self.PREFIX + "tools/mod.py:42", "/other/root/forge-1/repo/tools/mod.py:42",
                     "~/x/tools/mod.py:42", "mod.py:42", "x/tools/mod.py:42", "tools/mod.py:L42",
                     "tools/mod.py L42", "**tools/mod.py:42**", "[tools/mod.py:42](x)", "(tools/mod.py:42)",
                     "<tools/mod.py:42>", "`tools/mod.py:42`", "'tools/mod.py:42'", "tools/mod.py#L42",
                     "see tools/mod.py:42", "the whole module", "", 7, None]
        tree = {"tools/mod.py", "other.py"}
        for anchor in spellings:
            for kw in ({}, {"tree": tree}, {"files": ["tools/new.txt"], "tree": tree}):
                self.assertNotEqual(self.outcome(anchor, **kw)[0], "none", (anchor, kw))

    def test_only_exact_paths_auto_catch(self) -> None:
        for anchor in ("tools/mod.py:42", "./tools/mod.py:42", self.PREFIX + "tools/mod.py:42",
                       "**tools/mod.py:42**", "tools/mod.py:L42", "see tools/mod.py:42"):
            self.assertEqual(self.outcome(anchor), ("catch", "d1"), anchor)
        for anchor in ("b/tools/mod.py:42", "repo/tools/mod.py:42", "mod.py:42", "x/tools/mod.py:42",
                       "/other/root/forge-1/repo/tools/mod.py:42", self.PREFIX + "x/tools/mod.py:42"):
            self.assertEqual(self.outcome(anchor), ("hand", "d1"), anchor)

    def test_same_name_in_another_tree_file_never_auto_catches(self) -> None:
        d = [{"id": "d1", "file": "mise.toml", "line_start": 10, "line_end": 12}]
        tree = {"mise.toml", "templates/golden-path/mise.toml"}
        for anchor in (self.PREFIX + "templates/golden-path/mise.toml:11", "templates/golden-path/mise.toml:11"):
            self.assertEqual(pr.match({"anchor": anchor, "scenario": "x"}, d, repo_prefix=self.PREFIX,
                                      tree=tree), ("none", None), anchor)
            self.assertEqual(pr.match({"anchor": anchor, "scenario": "x"}, d, repo_prefix=self.PREFIX),
                             ("hand", "d1"), anchor)

    def test_changed_file_basename_goes_to_hand_list(self) -> None:
        d = self.D
        self.assertEqual(pr.match({"anchor": "telemetry/x.py:3", "scenario": "x"}, d,
                                  files=["tools/telemetry/x.py"]), ("hand", None))
        self.assertEqual(pr.match({"anchor": "other.py:3", "scenario": "x"}, d,
                                  files=["tools/telemetry/x.py"]), ("none", None))
        self.assertEqual(pr.match({"anchor": "tools/telemetry/x.py:3", "scenario": "x"}, d,
                                  files=["tools/telemetry/x.py"], tree={"tools/telemetry/x.py"}),
                         ("none", None))

    def test_score_strips_only_its_own_replay_prefix(self) -> None:
        digest = self.frozen()
        own = f"{self.root / 'forge-42' / 'repo'}/tools/mod.py:1"
        out = self.outputs({"lens1": [{"anchor": own, "scenario": "inverted flag"}],
                            "lens2": [{"anchor": "b/tools/mod.py:1", "scenario": "inverted flag"}],
                            "lens3": [{"anchor": "tools/new.txt:3", "scenario": "unrelated"}]})
        doc = self.scored(digest, out)
        per = doc["per_diff"]["forge-42"]
        self.assertEqual(per["lens1"]["caught"], ["d1"])
        self.assertEqual(per["lens2"]["caught"], [])
        self.assertEqual(per["lens3"], {"status": "scored", "caught": [], "unmatched": 1})
        self.assertEqual([h["finding"]["anchor"] for h in doc["hand_list"]], ["b/tools/mod.py:1"])


class PinnedReplay(Fixture):
    """Reforge item 3: freeze builds and pins the replay repository (closes
    reforge-pass-2 #4 at :579 and #5 at :493)."""

    def test_freeze_rebuilds_a_stale_repo(self) -> None:
        self.plant(probe="grep -q 'GOOD = 1' tools/mod.py")
        self.add_defect("d2", D2_PATCH, file="tools/new.txt", probe="! grep -q INSERTED tools/new.txt")
        self.select()
        diff = json.loads((self.root / "selection.json").read_text())["diffs"][0]
        pr.build_one(self.root, self.forge, diff, self.plants)  # with d2 applied
        defects = json.loads((self.plants / "forge-42.defects.json").read_text())
        (self.plants / "forge-42.defects.json").write_text(json.dumps(defects[:1]))
        digest = self.frozen(planted=True)
        repo = self.root / "forge-42" / "repo"
        self.assertNotIn("INSERTED", (repo / "tools" / "new.txt").read_text())
        self.assertEqual([d["id"] for d in self.manifest()["diffs"][0]["defects"]], ["d1"])
        self.run_cli("verify", "--expect", digest)

    def test_verify_pins_head_refs_and_history(self) -> None:
        digest = self.frozen()
        repo = self.root / "forge-42" / "repo"
        pinned = _git(repo, "rev-parse", "HEAD")
        _git(repo, "commit", "-q", "--allow-empty", "-m", "answer key: GOOD = 1")
        with self.assertRaisesRegex(SystemExit, "pinned replay_head"):
            self.run_cli("verify", "--expect", digest)
        _git(repo, "reset", "-q", "--hard", pinned)
        with self.assertRaisesRegex(SystemExit, "3 commits reachable"):
            self.run_cli("verify", "--expect", digest)
        _git(repo, "reflog", "expire", "--expire=all", "--all")
        _git(repo, "update-ref", "refs/heads/answer", pinned)
        with self.assertRaisesRegex(SystemExit, "only ref"):
            self.run_cli("verify", "--expect", digest)

    def test_verify_refuses_ignored_files_until_cleaned(self) -> None:
        digest = self.frozen()
        repo = self.root / "forge-42" / "repo"
        cache = repo / ".pytest_cache" / "v" / "cache"
        cache.mkdir(parents=True)
        (cache / "lastfailed").write_text('{"tools/test_mod.py::test_good": true}')
        self.assertEqual(_git(repo, "status", "--porcelain"), "")
        with self.assertRaisesRegex(SystemExit, "ignored files"):
            self.run_cli("verify", "--expect", digest)
        _git(repo, "clean", "-ffdxq")
        self.run_cli("verify", "--expect", digest)

    def test_freeze_build_is_deterministic(self) -> None:
        self.frozen()
        pinned = self.manifest()["diffs"][0]["replay_head"]
        other = self.tmp / "other"
        other.mkdir()
        diff = json.loads((self.root / "selection.json").read_text())["diffs"][0]
        self.assertEqual(pr.build_one(other, self.forge, diff, self.plants)["replay_head"], pinned)



class ReforgePass1(Fixture):
    """harmonic-forge#1765 reforge pass 1: the four survivors."""

    def test_unanchored_code_review_prose_naming_a_changed_file_goes_to_hand(self) -> None:
        rule = {"anchor_regex": pr.CODE_REVIEW_ANCHOR, "min_words": 5}
        text = ("Bug: https://github.com/o/r/blob/abc/tools/x.py#L42-L45 inverts the flag so every call fails\n"
                "In x.py, line 1 the default is wrong for every caller\n"
                "Nothing else of note in this review at all\n")
        found = pr.code_review_findings(text, rule, ["tools/x.py"])
        self.assertEqual(len(found), 2)
        d = [{"id": "d1", "file": "tools/x.py", "line_start": 42, "line_end": 42}]
        for f in found:
            self.assertEqual(pr.match(f, d, files=["tools/x.py"])[0], "hand")
        self.assertEqual(pr.code_review_findings(text, rule), [])

    def test_a_malformed_arm_output_is_not_scored(self) -> None:
        digest = self.frozen()
        out = self.outputs({"lens1": {"findings": [{"anchor": "tools/mod.py:1", "scenario": "x y"}]},
                            "lens2": [],
                            "code_review": "Unknown command: /code-review\n"})
        per = self.scored(digest, out)["per_diff"]["forge-42"]
        self.assertEqual(per["lens1"]["status"], "not scored")
        self.assertIn("not a list", per["lens1"]["reason"])
        self.assertEqual(per["code_review"]["status"], "not scored")
        self.assertEqual(per["lens2"]["status"], "scored")

    def test_each_hunk_is_windowed_separately(self) -> None:
        a, b = self.tmp / "a", self.tmp / "b"
        lines = [f"line {n}\n" for n in range(1, 401)]
        a.write_text("".join(lines))
        lines[1], lines[399] = "import x\n", "BUG\n"
        b.write_text("".join(lines))
        self.assertEqual(pr.changed_spans(a, b), [(2, 2), (400, 400)])
        self.assertEqual(pr.changed_lines(a, b), (2, 400))
        d = [{"id": "d1", "file": "a.py", "line_start": 2, "line_end": 400, "spans": [[2, 2], [400, 400]]}]
        self.assertEqual(pr.match({"anchor": "a.py:150", "scenario": "x"}, d), ("hand", "d1"))
        self.assertEqual(pr.match({"anchor": "a.py:395", "scenario": "x"}, d), ("catch", "d1"))

    def test_score_refuses_a_changed_scorer(self) -> None:
        digest = self.frozen()
        manifest = json.loads((self.root / "manifest.json").read_text())
        self.assertEqual(manifest["scorer_sha256"], pr.scorer_hash())
        out = self.outputs({"lens1": []})
        with mock.patch.object(pr, "scorer_hash", return_value="0" * 64):
            with self.assertRaises(SystemExit):
                self.run_cli("score", "--expect", digest, "--outputs", str(out))


class StickyWicketPatch(Fixture):
    """harmonic-forge#1765 sticky-wicket PATCH: the five epoch-2 pass-2 survivors."""

    def test_probe_state_does_not_leak_between_runs(self) -> None:  # E2P2 #1
        # The probe never reads tools/mod.py, so the plant is inert. Its first
        # run passes and leaves state in $HOME; a shared HOME would make every
        # later run fail on that state and freeze would accept the plant.
        probe = 'test -e "$HOME/.local/state/seen" && exit 1; touch "$HOME/.local/state/seen"'
        self.plant(probe=probe)
        self.select()
        self.assertIn("d1: probe passes on the original plus its own patch tree", self.freeze_refused())

    def test_mode_only_change_to_another_file_refused(self) -> None:  # E2P2 #2
        self.plant(probe="grep -q 'GOOD = 1' tools/mod.py")
        (self.plants / "forge-42" / "d1.patch").write_text(
            "diff --git a/tools/mod.py b/tools/mod.py\n" + D1_PATCH
            + "diff --git a/tools/new.txt b/tools/new.txt\nold mode 100644\nnew mode 100755\n")
        self.select()
        self.assertIn("d1: its patch changes ['tools/mod.py', 'tools/new.txt'], not exactly tools/mod.py",
                      self.freeze_refused())

    def test_badly_typed_finding_fields_are_not_scored(self) -> None:  # E2P2 #3
        digest = self.frozen()
        out = self.outputs({"lens1": [{"anchor": "tools/mod.py:1", "scenario": ["a", "b"]}],
                            "lens2": [{"anchor": 7, "scenario": "inverted flag"}],
                            "lens3": [{"anchor": "tools/mod.py:1", "scenario": "x", "prose": "no"}],
                            "lens4": [{"anchor": "tools/mod.py:1", "scenario": "inverted flag",
                                       "prose": None}]})
        per = self.scored(digest, out)["per_diff"]["forge-42"]
        for lens, field in (("lens1", "scenario"), ("lens2", "anchor"), ("lens3", "prose")):
            self.assertEqual(per[lens]["status"], "not scored", lens)
            self.assertIn(field, per[lens]["reason"], lens)
        self.assertEqual(per["lens4"]["caught"], ["d1"])

    def test_git_environment_of_the_caller_is_ignored(self) -> None:  # E2P2 #4
        decoy = self.tmp / "decoy"
        decoy.mkdir()
        _git(decoy, "init", "-q", "-b", "main")
        _git(decoy, "commit", "-q", "--allow-empty", "-m", "decoy")
        pinned = _git(decoy, "rev-parse", "HEAD")
        hook_env = {"GIT_DIR": str(decoy / ".git"), "GIT_INDEX_FILE": str(decoy / ".git" / "index")}
        with mock.patch.dict(os.environ, hook_env):
            digest = self.frozen()
        self.assertEqual(_git(decoy, "rev-parse", "HEAD"), pinned)
        self.assertEqual(_git(decoy, "rev-list", "--count", "--all"), "1")
        self.assertTrue((self.root / "forge-42" / "repo" / ".git").is_dir())
        self.run_cli("verify", "--expect", digest)

    def test_report_refuses_a_changed_scorer(self) -> None:  # E2P2 #5
        digest = self.frozen()
        out = self.outputs({"lens1": []})
        self.scored(digest, out)
        with mock.patch.object(pr, "scorer_hash", return_value="0" * 64):
            with self.assertRaisesRegex(SystemExit, "frozen scorer"):
                self.run_cli("report", "--expect", digest, "--outputs", str(out))


if __name__ == "__main__":
    unittest.main()
