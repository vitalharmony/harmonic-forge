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
import threading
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

_REAP_PATCH = unittest.mock.patch.object(belt_plan, "REAP_ENABLED", False)


def setUpModule():
    # harmonic-forge#1844: no in-process `main()` in this module reaps against the
    # real /proc; the reap tests turn it on only around fixture fakes.
    _REAP_PATCH.start()


def tearDownModule():
    _REAP_PATCH.stop()


def _run(lane, cwd=REPO, env_extra=None, args=()):
    # harmonic-forge#1746: LANE_ROUTE_MOD is scrubbed too; a lane session exports it.
    env = {k: v for k, v in os.environ.items() if k not in ("LANE", "LANE_ROUTE_MOD")}
    if lane is not None:
        env["LANE"] = lane
    # harmonic-forge#1844: the subprocess never signals a real watcher.
    env["BELT_PLAN_NO_REAP"] = "1"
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
        stale temp-dir sweep; #1453: then the pending UI plan grant sweep;
        #2242: then the merge grants not on GitHub yet."""
        self.assertEqual(json.loads(_run_vh("1").stdout)["tick"],
                         ["python3 ~/harmonic-forge/tools/precheck/gate_report.py --new-cases --mark-seen",
                          "python3 ~/harmonic-forge/tools/lane/tick_scan.py",
                          "python3 ~/harmonic-forge/tools/lane/tmp_sweep.py",
                          "python3 ~/harmonic-forge/tools/gh/ui_grant.py sweep",
                          "python3 ~/harmonic-forge/tools/gh/merge_grant.py sync"])
        for lane in ("2", "3"):
            self.assertNotIn("tick", json.loads(_run_vh(lane).stdout))

    def test_each_tick_command_passes_the_precheck_lint(self):
        """harmonic-forge#1929 AC2: every printed tick command is one step that
        harmonic-forge#1292's lint allows; the chained form is refused (control)."""
        sys.path.insert(0, str(HERE.parent / "precheck"))
        import lint  # noqa: PLC0415
        tick = json.loads(_run_vh("1").stdout)["tick"]
        self.assertEqual(len(tick), 5)
        for command in tick:
            self.assertIsNone(lint.refuses(command, None, set()), command)
        self.assertIsNotNone(lint.refuses(" ; ".join(belt_plan.TICK_COMMANDS), None, set()))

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



def _in_process(lane, *args, cwd, env_extra=None, live=True):
    """`belt_plan.main(args)` in this process, from `cwd`, with the supervisor
    claim's liveness stubbed to `live` (a subprocess has no live supervisor to
    find, and would wait `PLUGIN_CLAIM_WAIT_S` for one) and the belt tables
    built from the fixture manifest, as a subprocess would build them at import.
    Returns (rc, stdout, stderr)."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("LANE", "LANE_ROUTE_MOD", "BELT_PLUGIN_MONITOR")}
    env.update(FIXTURE.env)
    if lane is not None:
        env["LANE"] = lane
    env.update(env_extra or {})
    here = os.getcwd()
    out, err = io.StringIO(), io.StringIO()
    try:
        os.chdir(cwd)
        with unittest.mock.patch.dict(os.environ, env, clear=True):
            canon = watch_lane_posts._build_canonical_belts(watch_lane_posts.manifest_workspaces())
        with unittest.mock.patch.dict(os.environ, env, clear=True), \
                unittest.mock.patch.object(belt_plan, "CANONICAL_BELTS", canon), \
                unittest.mock.patch.object(belt_plan, "PLUGIN_BELTS",
                                           watch_lane_posts._build_plugin_belts(canon)), \
                unittest.mock.patch.object(belt_plan, "claim_is_live", return_value=live), \
                unittest.mock.patch.object(belt_plan, "PLUGIN_CLAIM_WAIT_S", 0), \
                unittest.mock.patch.object(belt_plan, "REAP_ENABLED", False), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = belt_plan.main(list(args))
            except SystemExit as exc:
                rc = exc.code
    finally:
        os.chdir(here)
    return subprocess.CompletedProcess(args, rc, out.getvalue(), err.getvalue())


class PluginMonitor(unittest.TestCase):
    """harmonic-forge#1746: the lane plugin's monitor serves the belt."""

    def _plugin_run(self, lane, *args, cwd=None, live=True):
        return _in_process(lane, *args, cwd=cwd or FIXTURE.checkouts["alpha"],
                           env_extra={"LANE_ROUTE_MOD": "1"}, live=live)

    def test_lane1_serves_the_checkouts_repo_from_the_plugin(self):
        out = self._plugin_run("1")
        self.assertEqual(out.returncode, 0, out.stderr)
        plan = json.loads(out.stdout)
        self.assertEqual(plan["plugin_monitor"], belt_plan.PLUGIN_MONITOR_DESCRIPTION)
        self.assertEqual(plan["monitor"]["description"], "Lane 1 belt (vh, o/alpha)")
        self.assertNotIn("TaskList", plan["report"])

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
        out = _in_process("1", "--exec-plugin-monitor", cwd=FIXTURE.outside,
                          env_extra={"LANE_ROUTE_MOD": "1", "BELT_PLUGIN_MONITOR": "1"})
        self.assertEqual(out.returncode, 1)
        self.assertIn("no workspace", out.stdout)
        self.assertTrue(out.stdout.startswith("belt-plugin-monitor: not started:"), out.stdout)

    def test_exec_sends_stderr_to_a_log_before_the_watcher(self):
        entry = {"argv": ["--x"], "repo": "o/alpha"}
        with tempfile.TemporaryDirectory() as tmp, \
                unittest.mock.patch.object(belt_plan, "PLUGIN_LOG_DIR", Path(tmp)), \
                unittest.mock.patch.object(belt_plan, "workspace_for", return_value="vh"), \
                unittest.mock.patch.object(belt_plan, "plugin_belt", return_value=entry), \
                unittest.mock.patch.object(belt_plan.os, "dup2") as dup2, \
                unittest.mock.patch.object(belt_plan.os, "execv") as execv, \
                unittest.mock.patch.dict(os.environ, {"LANE": "1", "BELT_PLUGIN_MONITOR": "1"}):
            belt_plan.exec_plugin_monitor(tmp)
            self.assertEqual(dup2.call_args.args[1], 2)
            self.assertTrue((Path(tmp) / "plugin-l1-vh-o__alpha.log").exists())
        execv.assert_called_once()
        self.assertEqual(execv.call_args.args[1][1:], [str(belt_plan.WATCHER_PATH), "--x"])

    def test_another_repos_belt_is_never_marked_plugin_served(self):
        """epoch-2 E4: the claim reads live (stubbed), so only the repo check
        keeps the plugin belt of o/alpha from serving a plan for o/delta; the
        operator's real claim file is never read and nothing waits."""
        served = {"workspace": "vh", "repo": "o/alpha", "argv": []}
        with unittest.mock.patch.object(belt_plan, "workspace_for", return_value="vh"), \
                unittest.mock.patch.object(belt_plan, "plugin_belt", return_value=served), \
                unittest.mock.patch.object(belt_plan, "canonical_calls",
                                           side_effect=lambda *_a: {"monitor": {}, "loop": {},
                                                                    "report": ""}), \
                unittest.mock.patch.object(belt_plan, "claim_is_live", return_value=True), \
                unittest.mock.patch.object(belt_plan, "PLUGIN_CLAIM_WAIT_S", 0), \
                unittest.mock.patch.object(belt_plan, "REAP_ENABLED", False), \
                unittest.mock.patch.dict(os.environ, {"LANE": "1", "LANE_ROUTE_MOD": "1"}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            # The control: the same stubs serve the plugin belt's own repo.
            self.assertEqual(belt_plan.main(["--repo", "o/alpha"]), 0)
            self.assertIn("plugin_monitor", json.loads(out.getvalue()))
            out.seek(0)
            out.truncate()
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


class SupervisorClaim(unittest.TestCase):
    """harmonic-forge#1746 point 5 (S4, N1, N2): served-ness is the supervisor's
    claim, written by `--exec-plugin-monitor` before the exec, and read live."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patcher = unittest.mock.patch.object(belt_plan, "PLUGIN_LOG_DIR", Path(self._tmp.name))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _exec(self, entry, env):
        """Run `exec_plugin_monitor` with the exec stubbed; returns (rc, stdout,
        the claim as it stood at the exec, or None, execv mock)."""
        seen = {}

        def execv(*_a):
            path = belt_plan.claim_path("1", "vh", entry and entry.get("repo"))
            seen["claim"] = json.loads(path.read_text()) if path.exists() else None

        with unittest.mock.patch.object(belt_plan, "workspace_for", return_value="vh"), \
                unittest.mock.patch.object(belt_plan, "plugin_belt", return_value=entry), \
                unittest.mock.patch.object(belt_plan.os, "dup2"), \
                unittest.mock.patch.object(belt_plan.os, "getppid", return_value=4242), \
                unittest.mock.patch.object(belt_plan, "_process_start_time", return_value=99), \
                unittest.mock.patch.object(belt_plan, "_nearest_session_pid", return_value=777), \
                unittest.mock.patch.object(belt_plan.os, "execv", side_effect=execv) as ex, \
                unittest.mock.patch.dict(os.environ, env), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            rc = belt_plan.exec_plugin_monitor(self._tmp.name)
        return rc, out.getvalue(), seen.get("claim"), ex

    def test_the_claim_is_written_before_the_exec(self):
        entry = {"argv": ["--x"], "repo": "o/alpha"}
        _rc, _out, claim, execv = self._exec(entry, {"LANE": "1", "BELT_PLUGIN_MONITOR": "1"})
        execv.assert_called_once()
        self.assertEqual(claim, {"supervisor_pid": 4242, "supervisor_start": 99,
                                 "session_pid": 777, "lane": "1", "workspace": "vh",
                                 "repo": "o/alpha"})

    def test_without_the_supervisor_variable_nothing_is_claimed_or_run(self):
        entry = {"argv": ["--x"], "repo": "o/alpha"}
        with unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BELT_PLUGIN_MONITOR", None)
            rc, out, _claim, execv = self._exec(entry, {"LANE": "1"})
        self.assertEqual(rc, 1)
        self.assertTrue(out.startswith("belt-plugin-monitor: not started:"), out)
        execv.assert_not_called()
        self.assertFalse(belt_plan.claim_path("1", "vh", "o/alpha").exists())

    def _claim(self, **over):
        me = os.getpid()
        body = {"supervisor_pid": me,
                "supervisor_start": watch_lane_posts._process_start_time(me),
                "session_pid": 777, "lane": "1", "workspace": "vh", "repo": "o/alpha"}
        body.update(over)
        path = belt_plan.claim_path("1", "vh", "o/alpha")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(body))

    def _live(self, session=777):
        with unittest.mock.patch.object(belt_plan, "_nearest_session_pid", return_value=session):
            return belt_plan.claim_is_live("1", "vh", "o/alpha")

    def test_a_live_same_session_supervisor_is_live(self):
        self._claim()
        self.assertTrue(self._live())

    def test_another_session_a_reused_pid_or_a_dead_supervisor_is_not(self):
        self._claim()
        self.assertFalse(self._live(session=778))
        self.assertFalse(self._live(session=None))
        self._claim(supervisor_start=-1)
        self.assertFalse(self._live())
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        self._claim(supervisor_pid=dead.pid)
        self.assertFalse(self._live())

    def test_the_claim_is_keyed_by_scope(self):
        self._claim()
        with unittest.mock.patch.object(belt_plan, "_nearest_session_pid", return_value=777):
            self.assertFalse(belt_plan.claim_is_live("1", "vh", None))
            self.assertFalse(belt_plan.claim_is_live("1", "vh", "o/beta"))

    def test_plugin_monitor_is_printed_only_for_a_live_claim(self):
        served = _in_process("1", cwd=FIXTURE.checkouts["alpha"],
                             env_extra={"LANE_ROUTE_MOD": "1"}, live=True)
        unserved = _in_process("1", cwd=FIXTURE.checkouts["alpha"],
                               env_extra={"LANE_ROUTE_MOD": "1"}, live=False)
        self.assertIn("plugin_monitor", json.loads(served.stdout))
        plan = json.loads(unserved.stdout)
        self.assertNotIn("plugin_monitor", plan)
        self.assertEqual(plan["monitor"]["description"], "Lane 1 belt (vh, o/alpha)")

    def test_it_waits_for_a_claim_still_being_written(self):
        """N1 (a): on a first arm the claim lands a moment after this script starts."""
        answers = iter([False, False, True])
        with unittest.mock.patch.object(belt_plan, "claim_is_live",
                                        side_effect=lambda *_a: next(answers)), \
                unittest.mock.patch.object(belt_plan, "PLUGIN_CLAIM_POLL_S", 0), \
                unittest.mock.patch.object(belt_plan, "PLUGIN_CLAIM_WAIT_S", 30):
            self.assertTrue(belt_plan.wait_for_claim("1", "vh", "o/alpha"))
        with unittest.mock.patch.object(belt_plan, "claim_is_live", return_value=False), \
                unittest.mock.patch.object(belt_plan, "PLUGIN_CLAIM_POLL_S", 0), \
                unittest.mock.patch.object(belt_plan, "PLUGIN_CLAIM_WAIT_S", 0):
            self.assertFalse(belt_plan.wait_for_claim("1", "vh", "o/alpha"))


class ParserTakesNoAbbreviation(unittest.TestCase):
    """harmonic-forge#1746 point 6 (N6): `--exec-p` must not reach
    `--exec-plugin-monitor` past the hook's substring deny."""

    def test_an_abbreviated_exec_flag_is_refused(self):
        for flag in ("--exec-p", "--exec", "--fall"):
            with self.subTest(flag=flag), \
                    unittest.mock.patch.object(belt_plan, "exec_plugin_monitor") as run, \
                    contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as caught:
                belt_plan.main([flag])
            self.assertEqual(caught.exception.code, 2)
            run.assert_not_called()


class SupervisorLoop(unittest.TestCase):
    """harmonic-forge#1746 point 1: the plugin monitor's command is a POSIX `sh`
    loop that restarts the belt on exit 75, passes any other status through, and
    trips a storm guard after more than 5 restarts in 10 minutes."""

    FAKE_PLAN = (
        "import json, os, sys\n"
        "state = os.environ['FAKE_STATE']\n"
        "codes = json.load(open(state))\n"
        "code = codes.pop(0) if codes else 0\n"
        "json.dump(codes, open(state, 'w'))\n"
        "with open(os.environ['FAKE_LOG'], 'a') as fh:\n"
        "    fh.write(json.dumps({'monitor': os.environ.get('BELT_PLUGIN_MONITOR'),\n"
        "                         'head': os.environ.get('BELT_CODE_HEAD'),\n"
        "                         'argv': sys.argv[1:]}) + '\\n')\n"
        "sys.exit(code)\n")

    def _run(self, codes, times=None):
        """Run the supervisor over a fake `belt_plan.py` exiting `codes` in turn.
        `date +%s` answers `times` (seconds from 1000000) in turn, one per
        restart. Returns (process, runs, head, plugin root)."""
        command = json.loads((REPO / "tools/routing/mod/.claude-plugin/plugin.json")
                             .read_text(encoding="utf-8"))["experimental"]["monitors"][0]["command"]
        times = list(range(0, 3000, 1)) if times is None else list(times)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin_root = root / "tools" / "routing" / "mod"
            plugin_root.mkdir(parents=True)
            (root / "tools" / "lane").mkdir()
            (root / "tools" / "lane" / "belt_plan.py").write_text(self.FAKE_PLAN)
            _git("-C", tmp, "init", "-q", "-b", "main")
            _git("-C", tmp, "-c", "user.name=t", "-c", "user.email=t@t",
                 "commit", "-q", "--allow-empty", "-m", "init")
            head = subprocess.run(["git", "-C", tmp, "rev-parse", "HEAD"], capture_output=True,
                                  text=True, check=True).stdout.strip()
            (root / "state.json").write_text(json.dumps(codes))
            env = {k: v for k, v in os.environ.items()
                   if k not in ("BELT_PLUGIN_MONITOR", "BELT_CODE_HEAD")}
            env.update(LANE="1", HOME=tmp, CLAUDE_PLUGIN_ROOT=str(plugin_root),
                       FAKE_STATE=str(root / "state.json"), FAKE_LOG=str(root / "log"))
            bin_dir = root / "bin"
            bin_dir.mkdir()
            (root / "times").write_text("".join(f"{1000000 + t}\n" for t in times))
            fake = bin_dir / "date"
            fake.write_text(f"#!/bin/sh\nhead -n 1 {root}/times\n"
                            f"tail -n +2 {root}/times > {root}/times.next\n"
                            f"mv {root}/times.next {root}/times\n")
            fake.chmod(0o755)
            env["PATH"] = f"{bin_dir}:{env['PATH']}"
            out = subprocess.run(["sh", "-c", command], env=env, capture_output=True,
                                 text=True, timeout=60)
            runs = [json.loads(line) for line in (root / "log").read_text().splitlines()]
        return out, runs, head, str(plugin_root)

    def test_exit_75_restarts_silently_with_the_plugin_environment(self):
        out, runs, head, _root = self._run([75, 75, 0])
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout, "")
        self.assertEqual(len(runs), 3)
        for run in runs:
            self.assertEqual(run, {"monitor": "1", "head": head,
                                   "argv": ["--exec-plugin-monitor"]})

    def test_any_other_status_ends_the_loop_with_it(self):
        for code in (1, 2, 4):
            with self.subTest(code=code):
                out, runs, _head, _root = self._run([code, 0])
                self.assertEqual(out.returncode, code)
                self.assertEqual(len(runs), 1)
                self.assertEqual(out.stdout, "")

    def test_the_storm_guard_trips_after_five_restarts_in_ten_minutes(self):
        out, runs, _head, _root = self._run([75] * 20)
        self.assertEqual(out.returncode, 3)
        self.assertEqual(len(runs), 6)
        lines = out.stdout.splitlines()
        self.assertEqual(len(lines), 1, out.stdout)
        self.assertTrue(lines[0].startswith("belt-plugin-monitor: not started: storm guard"),
                        lines[0])
        self.assertIn("/.claude/state/belt/plugin-l1-", lines[0])
        self.assertIn("belt_plan.py --fallback", lines[0])

    def test_six_restarts_just_inside_ten_minutes_trip(self):
        """epoch-2 E5: the window is 600 s, not anything shorter."""
        for times in ([0, 110, 220, 330, 440, 550], [0, 1, 2, 3, 4, 599]):
            with self.subTest(times=times):
                out, runs, _head, _root = self._run([75] * 20, times=times)
                self.assertEqual(out.returncode, 3, out.stdout)
                self.assertEqual(len(runs), 6)

    def test_six_restarts_spread_past_ten_minutes_do_not(self):
        """... and not anything longer."""
        for times in ([0, 120, 240, 360, 480, 601], [0, 1, 2, 3, 4, 600]):
            with self.subTest(times=times):
                out, runs, _head, _root = self._run([75] * 6 + [0], times=times)
                self.assertEqual(out.returncode, 0, out.stdout)
                self.assertEqual(len(runs), 7)

    def test_restarts_older_than_ten_minutes_do_not_count(self):
        """At one restart per 200 s at most three fall inside any 10 minutes."""
        out, runs, _head, _root = self._run([75] * 12 + [0], times=range(0, 2600, 200))
        self.assertEqual(out.returncode, 0, out.stdout)
        self.assertEqual(len(runs), 13)


#: harmonic-forge#1844 fixtures. Every pid is above any real pid_max, the /proc
#: tree is a temp directory, and `kill` only records: nothing here can signal a
#: real process.
_CLAUDE, _OTHER_CLAUDE = 9_000_000, 9_000_900
_NOW, _EARLIER = "now-conversation", "earlier-conversation"
_HOME = "/home/tester"
_UNSCOPED = ("python3 " + belt_plan.WATCHER + " --all-worktrees --queue-for l1 --watch l2"
             " --watch l3 --interval 300 --deadline-seconds 1800 --workspace vh")
_SCOPED = _UNSCOPED + " --scope-repo o/alpha"


def _expanded(command):
    """The argv the kernel shows once the Monitor's shell expanded `~`."""
    return [t.replace("~", _HOME, 1) if t.startswith("~/") else t for t in command.split()]


class _Proc:
    """A fixture `/proc`: `cmdline` and `environ` as the kernel writes them, plus
    the `claude` ancestor and start time the fake helpers read."""

    def __init__(self, test):
        tmp = tempfile.TemporaryDirectory()
        test.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.killed = []

    def add(self, pid, command, *, claude=_CLAUDE, session=_EARLIER, start=100):
        d = self.root / str(pid)
        d.mkdir()
        (d / "cmdline").write_bytes(("\0".join(_expanded(command)) + "\0").encode())
        env = [f"HOME={_HOME}"] + ([f"CLAUDE_CODE_SESSION_ID={session}"] if session else [])
        (d / "environ").write_bytes(("\0".join(env) + "\0").encode())
        (d / "claude").write_text(str(claude))
        (d / "start").write_text(str(start))
        return pid

    def session_pid(self, pid):
        try:
            return int((self.root / str(pid) / "claude").read_text())
        except OSError:
            return None

    def start_time(self, pid):
        try:
            return int((self.root / str(pid) / "start").read_text())
        except OSError:
            return None

    def kill(self, pid, sig):
        """Records the signal and marks the pid dead, as SIGTERM does the watcher."""
        self.killed.append((pid, sig))
        (self.root / str(pid) / "start").unlink(missing_ok=True)

    def reap(self, command, **kw):
        kw.setdefault("kill", self.kill)
        kw.setdefault("start_time", self.start_time)
        kw.setdefault("session_pid", self.session_pid)
        kw.setdefault("my_session", _NOW)
        kw.setdefault("my_claude", _CLAUDE)
        return _REAL_REAP(command, proc_root=self.root, **kw)


_REAL_REAP = belt_plan.reap_stale_watchers


class ReapsStaleWatchers(unittest.TestCase):
    """harmonic-forge#1844: `belt_plan.py` SIGTERMs this claude process's
    earlier-conversation watcher of the same scope, and nothing else."""

    def setUp(self):
        patcher = unittest.mock.patch.dict(os.environ, {"HOME": _HOME})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_i_an_earlier_conversations_watcher_is_killed_and_reported(self):
        proc = _Proc(self)
        pid = proc.add(9_000_001, _UNSCOPED)
        self.assertEqual(proc.reap(_UNSCOPED), {"reaped": [pid], "survivors": []})
        self.assertEqual(proc.killed, [(pid, belt_plan.signal.SIGTERM)])

    def test_ii_another_claudes_watcher_is_never_killed(self):
        proc = _Proc(self)
        proc.add(9_000_001, _UNSCOPED, claude=_OTHER_CLAUDE)
        self.assertEqual(proc.reap(_UNSCOPED)["reaped"], [])
        self.assertEqual(proc.killed, [])

    def test_iii_no_other_scope_lane_or_workspace_is_killed_either_way(self):
        others = {
            "lane": _UNSCOPED.replace("--queue-for l1", "--queue-for l2"),
            "workspace": _UNSCOPED.replace("--workspace vh", "--workspace leasepal"),
            "other scope": _UNSCOPED + " --scope-repo o/beta",
        }
        for plan, mine, theirs in ((_UNSCOPED, _UNSCOPED, _SCOPED),
                                   (_SCOPED, _SCOPED, _UNSCOPED)):
            with self.subTest(plan=plan):
                proc = _Proc(self)
                target = proc.add(9_000_001, mine)
                proc.add(9_000_002, theirs)
                for n, command in enumerate(others.values(), start=3):
                    proc.add(9_000_000 + n, command)
                read = []

                def session_pid(pid):
                    read.append(pid)
                    return proc.session_pid(pid)
                self.assertEqual(proc.reap(plan, session_pid=session_pid)["reaped"], [target])
                self.assertEqual([pid for pid, _ in proc.killed], [target])
                # Never even selected: the pre-signal re-check repeats the argv
                # test, so only this read (which follows the argv test) shows the
                # selection itself is exact.
                self.assertEqual(set(read), {target})

    def _main(self, proc, calls, *, served=False, lane="1", args=("--repo", "o/alpha"),
              **reap_kw):
        """`main()` with the reap on, served by the fixture, and the plan stubbed
        to `calls`. Returns the printed JSON."""
        entry = {"workspace": "vh", "repo": "o/alpha" if "--repo" in args else None,
                 "argv": []}
        env = {"LANE": lane, "LANE_ROUTE_MOD": "1"} if served else {"LANE": lane}
        with unittest.mock.patch.dict(os.environ, env), \
                unittest.mock.patch.object(belt_plan, "REAP_ENABLED", True), \
                unittest.mock.patch.object(belt_plan, "reap_stale_watchers",
                                           side_effect=lambda c: proc.reap(c, **reap_kw)), \
                unittest.mock.patch.object(belt_plan, "workspace_for", return_value="vh"), \
                unittest.mock.patch.object(belt_plan, "plugin_belt", return_value=entry), \
                unittest.mock.patch.object(belt_plan, "canonical_calls",
                                           side_effect=lambda *_a: json.loads(json.dumps(calls))), \
                unittest.mock.patch.object(belt_plan, "claim_is_live", return_value=True), \
                unittest.mock.patch.object(belt_plan, "PLUGIN_CLAIM_WAIT_S", 0), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            if not served:
                os.environ.pop("LANE_ROUTE_MOD", None)
            self.assertEqual(belt_plan.main(list(args)), 0)
        return json.loads(out.getvalue())

    def test_iv_the_plugin_served_plan_reaps_the_stale_harness_watcher_only(self):
        # Pass-1 survivor 2: the plugin watcher takes the same lock, so a served
        # plan reaps too. The plugin watcher itself has the real plugin shape
        # (`_build_plugin_belts`: an absolute interpreter path and no
        # `--deadline-seconds` pair), so its argv[1:] never equals the harness's.
        proc = _Proc(self)
        stale = proc.add(9_000_001, _SCOPED)
        plugin = proc.add(9_000_002, _SCOPED.replace("python3 ", "/usr/bin/python3 ", 1)
                          .replace(" --deadline-seconds 1800", ""))
        plan = self._main(proc, {"monitor": {"command": _SCOPED}, "loop": {}, "report": ""},
                          served=True)
        self.assertIn("plugin_monitor", plan)
        self.assertEqual(plan["reaped"], [stale])
        self.assertEqual(proc.killed, [(stale, belt_plan.signal.SIGTERM)])
        self.assertNotIn(plugin, [pid for pid, _ in proc.killed])

    def test_v_nothing_to_reap_leaves_every_other_key_unchanged(self):
        proc = _Proc(self)
        proc.add(9_000_001, _SCOPED, claude=_OTHER_CLAUDE)
        calls = {"monitor": {"command": _SCOPED, "description": "d", "timeout_ms": 1},
                 "loop": {"skill": "loop", "args": "a"}, "report": "r", "heartbeat": "h"}
        self.assertEqual(self._main(proc, calls), {**calls, "reaped": []})
        self.assertEqual(proc.killed, [])

    def test_vi_the_current_conversations_live_belt_is_never_killed(self):
        proc = _Proc(self)
        proc.add(9_000_001, _UNSCOPED, session=_NOW)
        proc.add(9_000_002, _UNSCOPED, session=None)
        self.assertEqual(proc.reap(_UNSCOPED)["reaped"], [])
        self.assertEqual(proc.killed, [])

    def test_vii_a_pid_whose_start_time_changes_before_the_signal_is_not_killed(self):
        proc = _Proc(self)
        pid = proc.add(9_000_001, _UNSCOPED)
        reads = []

        def start_time(p):
            # Selection reads 100; by the re-check the pid has been reused.
            reads.append(p)
            return 100 if len(reads) == 1 else 200
        self.assertEqual(proc.reap(_UNSCOPED, start_time=start_time)["reaped"], [])
        self.assertEqual(proc.killed, [])
        self.assertEqual(reads[:2], [pid, pid])

    def test_viii_a_pid_that_does_not_die_is_a_survivor(self):
        proc = _Proc(self)
        pid = proc.add(9_000_001, _SCOPED)
        sent = []
        result = proc.reap(_SCOPED, kill=lambda p, s: sent.append(p), wait_s=0.0)
        self.assertEqual(result, {"reaped": [pid], "survivors": [pid]})
        plan = self._main(proc, {"monitor": {"command": _SCOPED}, "loop": {}, "report": ""},
                          kill=lambda p, s: sent.append(p), wait_s=0.0)
        self.assertEqual(plan["reaped"], [pid])
        self.assertEqual(plan["reap_survivors"], [pid])
        self.assertEqual(sent, [pid, pid])


    def test_ix_an_undecodable_ancestor_comm_is_skipped_and_the_plan_prints(self):
        # Pass-1 survivor 1: the real `_nearest_session_pid` walks a fixture /proc
        # whose candidate's parent has a comm that is not UTF-8.
        proc = _Proc(self)
        pid = proc.add(9_000_001, _SCOPED)
        parent = 9_000_002
        (proc.root / str(pid) / "comm").write_bytes(b"python3\n")
        (proc.root / str(pid) / "status").write_bytes(
            f"Name:\tpython3\nPPid:\t{parent}\n".encode())
        (proc.root / str(parent)).mkdir()
        (proc.root / str(parent) / "comm").write_bytes(b"\xff\xfebad\n")
        (proc.root / str(parent) / "status").write_bytes(b"Name:\t\xff\xfebad\nPPid:\t1\n")
        root = str(proc.root)

        def fixture_path(path):
            return Path(str(path).replace("/proc", root, 1))
        with unittest.mock.patch.object(watch_lane_posts, "Path", fixture_path):
            plan = self._main(proc, {"monitor": {"command": _SCOPED}, "loop": {}, "report": ""},
                              session_pid=belt_plan._nearest_session_pid)
        self.assertEqual(plan["monitor"], {"command": _SCOPED})
        self.assertEqual(plan["reaped"], [])
        self.assertNotIn("reap_survivors", plan)
        self.assertEqual(proc.killed, [])

    def test_x_a_pid_reused_between_the_reads_never_pairs_old_session_and_new_start(self):
        # Pass-1 survivor 3: the earlier conversation's watcher exits and the
        # current conversation's watcher takes its pid right after the session
        # id is read. The start time was read first, so the re-check sees the
        # reuse and nothing is signalled.
        proc = _Proc(self)
        pid = proc.add(9_000_001, _UNSCOPED, session=_EARLIER, start=100)
        real_session_id = belt_plan._proc_session_id

        def session_id_then_reuse(root, p):
            seen = real_session_id(root, p)
            if p == pid:
                (proc.root / str(p) / "environ").write_bytes(
                    f"HOME={_HOME}\0CLAUDE_CODE_SESSION_ID={_NOW}\0".encode())
                (proc.root / str(p) / "start").write_text("200")
            return seen
        with unittest.mock.patch.object(belt_plan, "_proc_session_id", session_id_then_reuse):
            result = proc.reap(_UNSCOPED)
        self.assertEqual(result, {"reaped": [], "survivors": []})
        self.assertEqual(proc.killed, [])

    def test_xi_main_reaps_under_fallback_and_unscoped(self):
        # Pass-1 survivor 4: `main()` reaps on every argument shape, not only --repo.
        for name, kw, command in (
                ("fallback", {"served": True, "args": ("--fallback", "--repo", "o/alpha")},
                 _SCOPED),
                ("unscoped", {"lane": "2", "args": ()},
                 _UNSCOPED.replace("--queue-for l1", "--queue-for l2"))):
            with self.subTest(name):
                proc = _Proc(self)
                pid = proc.add(9_000_001, command)
                plan = self._main(proc, {"monitor": {"command": command}, "loop": {},
                                         "report": ""}, **kw)
                self.assertNotIn("plugin_monitor", plan)
                self.assertEqual(plan["reaped"], [pid])
                self.assertEqual(proc.killed, [(pid, belt_plan.signal.SIGTERM)])

    def test_xii_the_wait_sees_a_watcher_that_exits_after_the_signal(self):
        # Pass-1 survivor 5: SIGTERM is asynchronous; the pid dies a little later,
        # well inside `wait_s`, and is reaped, not a survivor.
        proc = _Proc(self)
        pid = proc.add(9_000_001, _SCOPED)
        timers = []

        def kill_later(p, sig):
            proc.killed.append((p, sig))
            timer = threading.Timer(
                0.5, lambda: (proc.root / str(p) / "start").unlink(missing_ok=True))
            timers.append(timer)
            timer.start()
        self.addCleanup(lambda: [t.join() for t in timers])
        result = proc.reap(_SCOPED, kill=kill_later, wait_s=5.0)
        self.assertEqual(result, {"reaped": [pid], "survivors": []})
        self.assertEqual(proc.killed, [(pid, belt_plan.signal.SIGTERM)])

    def test_xiii_an_unknown_caller_session_or_claude_signals_nothing(self):
        # Pass-1 survivor 6: both caller-identity guards fail closed.
        with self.subTest("no caller session id"):
            proc = _Proc(self)
            proc.add(9_000_001, _UNSCOPED)
            for missing in (None, ""):
                self.assertEqual(proc.reap(_UNSCOPED, my_session=missing),
                                 {"reaped": [], "survivors": []})
            self.assertEqual(proc.killed, [])
        with self.subTest("caller claude ancestor unresolvable"):
            proc = _Proc(self)
            pid = proc.add(9_000_001, _UNSCOPED)
            # Neither the caller nor the candidate resolves a claude ancestor, so
            # without the guard None would equal None.
            (proc.root / str(pid) / "claude").unlink()
            self.assertEqual(proc.reap(_UNSCOPED, my_claude=None),
                             {"reaped": [], "survivors": []})
            self.assertEqual(proc.killed, [])

    def test_xiv_a_fast_forward_reexecd_watcher_is_reaped(self):
        # Pass-2 survivor 1: `staleness_ff._reexec` re-execs a harness watcher as
        # [sys.executable, *sys.argv], so argv[0] is an absolute interpreter
        # path. The same tail under a python argv[0] is reaped; under a
        # non-python argv[0] it is not.
        proc = _Proc(self)
        reexecd = proc.add(9_000_001, _SCOPED.replace("python3 ", "/opt/py/bin/python3.13 ", 1))
        bash = proc.add(9_000_002, _SCOPED.replace("python3 ", "/bin/bash ", 1))
        self.assertEqual(proc.reap(_SCOPED), {"reaped": [reexecd], "survivors": []})
        self.assertEqual(proc.killed, [(reexecd, belt_plan.signal.SIGTERM)])
        self.assertNotIn(bash, [pid for pid, _ in proc.killed])


if __name__ == "__main__":
    unittest.main()
