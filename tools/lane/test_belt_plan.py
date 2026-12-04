"""harmonic-forge#659 AC2 -- `belt_plan.py` is the one source of the arming calls.

harmonic-forge#917 AC1 -- the Monitor command carries the workspace of the
checkout `belt_plan.py` runs from, a lane worktree resolves to its main
checkout's workspace, a per-issue worktree resolves through git, and a
directory outside every onboarded checkout is refused.
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "belt_plan.py"
REPO = HERE.parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "gh"))
import belt_plan  # noqa: E402
import watch_lane_posts  # noqa: E402

PROTOCOL = (
    '[project.protocol]\nworktree_name = "{checkout}-lane{lane}"\n'
    'l1_post_task = "l1-post"\nlane_comment_task = "lane-comment"\n'
    'gate_checkout_task = "gate-checkout"\nlane3_begin_task = "lane3-begin"\n'
    'lane3_end_task = "lane3-end"\ngate_task = "check"\nruns_lane3 = true\n')


def _run(lane, cwd=REPO, env_extra=None, args=()):
    # harmonic-forge#1746: LANE_ROUTE_MOD is scrubbed too; a lane session exports it.
    env = {k: v for k, v in os.environ.items() if k not in ("LANE", "LANE_ROUTE_MOD")}
    if lane is not None:
        env["LANE"] = lane
    env.update(env_extra or {})
    return subprocess.run([sys.executable, str(SCRIPT), *args], env=env, cwd=str(cwd),
                          capture_output=True, text=True)


def _entry(lane, workspace):
    return next(e for e in watch_lane_posts.CANONICAL_BELTS[lane]
                if e["workspace"] == workspace)


def _git(*args):
    subprocess.run(["git", *args], check=True, capture_output=True, text=True)


class _Fixture:
    """Three onboarded checkouts in three workspaces, a lane worktree, a per-issue
    git worktree and an unregistered directory. Hermetic: the real checkout this
    test runs from (a CI runner path, say) is registered nowhere."""

    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = self.root = Path(self._tmp.name)
        self.checkouts = {}
        rows = []
        for name, ws, prefix in (("alpha", "vh", "A"), ("beta", "leasepal", "B"),
                                 ("gamma", "kenekted", "C")):
            checkout = root / name
            checkout.mkdir()
            _git("-C", str(checkout), "init", "-q", "-b", "main")
            _git("-C", str(checkout), "-c", "user.name=t", "-c", "user.email=t@t",
                 "commit", "-q", "--allow-empty", "-m", "init")
            self.checkouts[name] = checkout
            rows.append(f'[[project]]\nname = "{name}"\nprefix = "{prefix}"\n'
                        f'repo = "o/{name}"\naccount = "vitalharmony"\n'
                        f'path = "{checkout}"\nonboarded = true\nworkspace = "{ws}"\n'
                        + PROTOCOL)
        self.lane2 = root / "alpha-lane2"
        self.lane2.mkdir()
        self.impl = root / "impl" / "beta-12-impl"
        _git("-C", str(self.checkouts["beta"]), "worktree", "add", "-q", "--detach",
             str(self.impl))
        self.outside = root / "outside"
        self.outside.mkdir()
        manifest = root / "projects.toml"
        manifest.write_text("\n".join(rows), encoding="utf-8")
        self.env = {"FORGE_PROJECTS_MANIFEST": str(manifest)}

    def cleanup(self):
        self._tmp.cleanup()


FIXTURE: "_Fixture | None" = None


def setUpModule():
    global FIXTURE
    FIXTURE = _Fixture()


def tearDownModule():
    FIXTURE.cleanup()


def _run_vh(lane):
    """`belt_plan.py` from the fixture's `vh` checkout."""
    return _run(lane, cwd=FIXTURE.checkouts["alpha"], env_extra=FIXTURE.env)


class PlanOutput(unittest.TestCase):
    def test_monitor_command_is_built_from_the_table(self):
        for lane in ("1", "2", "3"):
            with self.subTest(lane=lane):
                out = _run_vh(lane)
                self.assertEqual(out.returncode, 0, out.stderr)
                plan = json.loads(out.stdout)
                expected = ("python3 ~/harmonic-forge/tools/gh/watch_lane_posts.py "
                            + " ".join(_entry(lane, "vh")["argv"]))
                self.assertEqual(plan["monitor"], {
                    "command": expected,
                    "description": f"Lane {lane} belt (vh)",
                    "timeout_ms": 1800000,
                })

    def test_command_follows_a_table_change_rather_than_a_retyped_copy(self):
        """Mutating the table must change the output; a retyped string would not."""
        entry = _entry("2", "vh")
        original = entry["argv"]
        try:
            entry["argv"] = ["--sentinel-flag"]
            self.assertTrue(belt_plan.canonical_calls("2", "vh")["monitor"]["command"]
                            .endswith("watch_lane_posts.py --sentinel-flag"))
        finally:
            entry["argv"] = original

    def test_loop_is_the_literal_invocation(self):
        plan = json.loads(_run_vh("3").stdout)
        self.assertEqual(plan["loop"], {"skill": "loop",
                                        "args": "30m proactively find work to do"})

    def test_report_template_names_both_ids(self):
        report = json.loads(_run_vh("1").stdout)["report"]
        self.assertIn("monitor task id", report)
        self.assertIn("loop job id", report)

    def test_belt_plan_tick_lane1_only(self):
        """harmonic-forge#1448 AC4 and #1477 AC2: Lane 1's tick runs the
        precheck report, then the lane's own task-list scan; #1600 AC3: then the
        stale temp-dir sweep; #1453: then the pending UI plan grant sweep."""
        self.assertEqual(json.loads(_run_vh("1").stdout)["tick"],
                         "python3 ~/harmonic-forge/tools/precheck/gate_report.py --new-cases --mark-seen"
                         " ; python3 ~/harmonic-forge/tools/lane/tick_scan.py"
                         " ; python3 ~/harmonic-forge/tools/lane/tmp_sweep.py"
                         " ; python3 ~/harmonic-forge/tools/gh/ui_grant.py sweep")
        for lane in ("2", "3"):
            self.assertNotIn("tick", json.loads(_run_vh(lane).stdout))

    def test_heartbeat_follows_the_monitor_scope(self):
        """harmonic-forge#1746 sticky-wicket PATCH: the skill runs `heartbeat`
        as given, so its `--scope` must be the armed belt's own repo, and
        absent for an unscoped belt."""
        unscoped = belt_plan.canonical_calls("2", "vh")["heartbeat"]
        self.assertEqual(unscoped, "python3 ~/harmonic-forge/tools/lane/belt_heartbeat.py "
                                   "read --lane 2 --workspace vh")
        scoped = [e for e in belt_plan.CANONICAL_BELTS["1"]
                  if e["workspace"] == "vh" and e.get("repo")]
        self.assertTrue(scoped)
        repo = scoped[0]["repo"]
        calls = belt_plan.canonical_calls("1", "vh", repo)
        self.assertTrue(calls["heartbeat"].endswith(f"--workspace vh --scope {repo}"))
        self.assertIn(repo, calls["monitor"]["description"])

    def test_the_skill_runs_the_printed_heartbeat(self):
        skill = (Path(belt_plan.__file__).resolve().parents[2]
                 / "skills" / "belt-and-suspenders" / "SKILL.md").read_text()
        self.assertIn("run the `heartbeat` command `belt_plan.py` printed, exactly as given", skill)
        self.assertNotIn("--scope <owner/repo>", skill)

    def test_no_lane_3_sweep_in_the_plan(self):
        self.assertNotIn("--sweep-for", _run_vh("3").stdout)


class WorkspaceScoping(unittest.TestCase):
    """harmonic-forge#917 AC1, against a fixture manifest of three workspaces."""

    def _command(self, cwd):
        out = _run("2", cwd=cwd, env_extra=FIXTURE.env)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)["monitor"]["command"]

    def test_each_checkout_prints_its_own_workspace(self):
        commands = {name: self._command(path) for name, path in FIXTURE.checkouts.items()}
        self.assertTrue(commands["alpha"].endswith("--workspace vh"), commands["alpha"])
        self.assertTrue(commands["beta"].endswith("--workspace leasepal"), commands["beta"])
        self.assertTrue(commands["gamma"].endswith("--workspace kenekted"), commands["gamma"])
        self.assertEqual(len(set(commands.values())), 3)

    def test_a_lane_worktree_prints_its_main_checkouts_workspace(self):
        self.assertTrue(self._command(FIXTURE.lane2)
                        .endswith("--workspace vh"))

    def test_a_per_issue_worktree_resolves_through_git(self):
        self.assertTrue(self._command(FIXTURE.impl).endswith("--workspace leasepal"))

    def test_outside_every_onboarded_checkout_is_refused(self):
        out = _run("2", cwd=FIXTURE.outside, env_extra=FIXTURE.env)
        self.assertEqual(out.returncode, 2)
        self.assertEqual(out.stdout, "")
        self.assertIn("no workspace", out.stderr)


class RefusesWithoutALane(unittest.TestCase):
    def test_invalid_or_missing_lane_exits_2(self):
        for lane in (None, "", "0", "4", "lane3", "l3"):
            with self.subTest(lane=lane):
                out = _run(lane)
                self.assertEqual(out.returncode, 2)
                self.assertEqual(out.stdout, "")
                self.assertIn("not 1, 2 or 3", out.stderr)

    def test_canonical_calls_raises_for_an_invalid_lane_or_workspace(self):
        with self.assertRaises(KeyError):
            belt_plan.canonical_calls("4", "vh")
        with self.assertRaises(KeyError):
            belt_plan.canonical_calls("2", "no-such-workspace")



class PluginMonitor(unittest.TestCase):
    """harmonic-forge#1746: the lane plugin's monitor serves the belt."""

    def _plugin_run(self, lane, *args, cwd=None):
        env = {**FIXTURE.env, "LANE_ROUTE_MOD": "1"}
        return _run(lane, cwd=cwd or FIXTURE.checkouts["alpha"], env_extra=env, args=args)

    def test_lane1_serves_the_checkouts_repo_from_the_plugin(self):
        out = self._plugin_run("1")
        self.assertEqual(out.returncode, 0, out.stderr)
        plan = json.loads(out.stdout)
        self.assertEqual(plan["plugin_monitor"], belt_plan.PLUGIN_MONITOR_DESCRIPTION)
        self.assertEqual(plan["monitor"]["description"], "Lane 1 belt (vh, o/alpha)")
        self.assertIn("TaskList", plan["report"])

    def test_a_per_issue_worktree_resolves_to_its_checkouts_repo(self):
        out = self._plugin_run("1", cwd=FIXTURE.impl)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["monitor"]["description"],
                         "Lane 1 belt (leasepal, o/beta)")

    def test_fallback_prints_the_scoped_harness_call_alone(self):
        out = self._plugin_run("1", "--fallback")
        self.assertEqual(out.returncode, 0, out.stderr)
        plan = json.loads(out.stdout)
        self.assertNotIn("plugin_monitor", plan)
        self.assertEqual(plan["monitor"]["description"], "Lane 1 belt (vh, o/alpha)")

    def test_lanes_2_and_3_refuse_a_repo_scope(self):
        for lane in ("2", "3"):
            with self.subTest(lane=lane):
                out = self._plugin_run(lane, "--repo", "o/alpha")
                self.assertEqual(out.returncode, 2)
                self.assertIn("harmonic-forge#1746", out.stderr)

    def test_lanes_2_and_3_serve_the_unscoped_belt(self):
        for lane in ("2", "3"):
            with self.subTest(lane=lane):
                plan = json.loads(self._plugin_run(lane).stdout)
                self.assertEqual(plan["plugin_monitor"], belt_plan.PLUGIN_MONITOR_DESCRIPTION)
                self.assertEqual(plan["monitor"]["description"], f"Lane {lane} belt (vh)")

    def test_without_the_plugin_nothing_changes(self):
        plan = json.loads(_run_vh("1").stdout)
        self.assertNotIn("plugin_monitor", plan)
        self.assertEqual(plan["monitor"]["description"], "Lane 1 belt (vh)")

    def test_exec_outside_a_checkout_says_not_started_and_fails(self):
        out = self._plugin_run("1", "--exec-plugin-monitor", cwd=FIXTURE.outside)
        self.assertEqual(out.returncode, 1)
        self.assertTrue(out.stdout.startswith("belt-plugin-monitor: not started:"), out.stdout)

    def test_exec_sends_stderr_to_a_log_before_the_watcher(self):
        entry = {"argv": ["--x"], "repo": "o/alpha"}
        with tempfile.TemporaryDirectory() as tmp, \
                unittest.mock.patch.object(belt_plan, "PLUGIN_LOG_DIR", Path(tmp)), \
                unittest.mock.patch.object(belt_plan, "workspace_for", return_value="vh"), \
                unittest.mock.patch.object(belt_plan, "plugin_belt", return_value=entry), \
                unittest.mock.patch.object(belt_plan.os, "dup2") as dup2, \
                unittest.mock.patch.object(belt_plan.os, "execv") as execv, \
                unittest.mock.patch.dict(os.environ, {"LANE": "1"}):
            belt_plan.exec_plugin_monitor(tmp)
            self.assertEqual(dup2.call_args.args[1], 2)
            self.assertTrue((Path(tmp) / "plugin-l1-vh-o__alpha.log").exists())
        execv.assert_called_once()
        self.assertEqual(execv.call_args.args[1][1:], [str(belt_plan.WATCHER_PATH), "--x"])

    def test_another_repos_belt_is_never_marked_plugin_served(self):
        served = {"workspace": "vh", "repo": "o/alpha", "argv": []}
        with unittest.mock.patch.object(belt_plan, "workspace_for", return_value="vh"), \
                unittest.mock.patch.object(belt_plan, "plugin_belt", return_value=served), \
                unittest.mock.patch.object(belt_plan, "canonical_calls",
                                           return_value={"monitor": {}, "loop": {}, "report": ""}), \
                unittest.mock.patch.dict(os.environ, {"LANE": "1", "LANE_ROUTE_MOD": "1"}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(belt_plan.main(["--repo", "o/delta"]), 0)
        self.assertNotIn("plugin_monitor", json.loads(out.getvalue()))

    def test_plugin_belt_stays_in_its_workspace(self):
        table = {"2": [{"workspace": "kenekted", "argv": ["k"]},
                       {"workspace": "vh", "argv": ["v"]}]}
        with unittest.mock.patch.object(belt_plan, "PLUGIN_BELTS", table):
            self.assertEqual(belt_plan.plugin_belt("2", "vh", "/nowhere")["argv"], ["v"])
            self.assertIsNone(belt_plan.plugin_belt("2", "leasepal", "/nowhere"))

    def test_lane1_without_a_scoped_entry_takes_the_unscoped_belt(self):
        """A workspace off the belt's accounts (leasepal) has no scoped entries."""
        table = {"1": [{"workspace": "leasepal", "argv": ["u"]}]}
        with unittest.mock.patch.object(belt_plan, "PLUGIN_BELTS", table), \
                unittest.mock.patch.object(belt_plan, "checkout_repo",
                                           return_value="leasepal-ml/app"), \
                unittest.mock.patch.dict(os.environ, {"LANE_ROUTE_MOD": "1"}):
            self.assertIsNone(belt_plan.lane1_scope("/x"))
            self.assertIsNone(belt_plan.resolve_repo("1", None, "/x"))
            self.assertEqual(belt_plan.plugin_belt("1", "leasepal", "/x")["argv"], ["u"])

    def test_plugin_json_declares_the_belt_monitor(self):
        manifest = json.loads((REPO / "tools/routing/mod/.claude-plugin/plugin.json")
                              .read_text(encoding="utf-8"))
        monitors = manifest["experimental"]["monitors"]
        self.assertEqual(len(monitors), 1)
        belt = monitors[0]
        self.assertEqual(belt["when"], "on-skill-invoke:belt-and-suspenders")
        self.assertEqual(belt["description"], belt_plan.PLUGIN_MONITOR_DESCRIPTION)
        self.assertIn("belt_plan.py --exec-plugin-monitor", belt["command"])
        self.assertTrue(belt["command"].startswith('LANE="${LANE}" '))


if __name__ == "__main__":
    unittest.main()
