"""harmonic-forge#1271: load-aware admission. Real processes and real locks where they matter."""
from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
import heavy_slot as hs  # noqa: E402

TOOL = Path(__file__).with_name("heavy_slot.py")
CONFIG = hs.load_config()
IDLE = hs.Reading(8, 0.5, 20.0, 1.0, 0.0)


def holder(age=1000.0, cores=4, gb=6, id_="h1"):
    return {"id": id_, "admitted_at": 10_000.0 - age, "cores": cores, "gb": gb}


def decide(reading=IDLE, holders=(), waited=0.0, need=(4, 6)):
    return hs.decide(need, reading, list(holders), 10_000.0, CONFIG, waited)[0]


def _wrapper(task: str) -> tuple[str, str]:
    """The task's two heavy-slot lines (harmonic-forge#1682): the root resolver, then the run."""
    run = tomllib.loads((TOOL.parent.parent.parent / "mise.toml").read_text())["tasks"][task]["run"]
    lines = [l.strip() for l in run.splitlines()]
    resolve = next(l for l in lines if l.startswith("hs=$("))
    return resolve, next(l for l in lines if l.startswith('if [ -f "$hs" ]'))


class _WrapperFixture:
    """A fake worktree (cwd) with its own stub heavy_slot.py, fake forge roots, a fake
    HOME and a fake instance.toml. Every stub writes a marker and execs the command
    after `--`, which writes `cmd` and exits CMD_RC. Nothing touches the real queue."""
    STUB = ("import os, sys\nfrom pathlib import Path\n"
            "Path(os.environ['MARKERS'], {name!r}).write_text('ran')\n"
            "argv = sys.argv[sys.argv.index('--') + 1:]\nos.execvp(argv[0], argv)\n")

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.marker_dir = tmp / "markers"
        self.marker_dir.mkdir()
        self.cwd = tmp / "worktree"
        (self.cwd / "tools" / "settings").mkdir(parents=True)
        (self.cwd / "tools" / "settings" / "instance.py").write_text(
            (TOOL.parent.parent / "settings" / "instance.py").read_text())
        for directory, name in ((tmp / "root", "root"), (self.cwd, "cwd"),
                                (tmp / "home" / "harmonic-forge", "home"), (tmp / "declared", "declared")):
            (directory / "tools" / "lane").mkdir(parents=True)
            (directory / "tools" / "hooks").mkdir(parents=True)
            (directory / "tools" / "lane" / "heavy_slot.py").write_text(self.STUB.format(name=name))
        (tmp / "bare" / "tools" / "hooks").mkdir(parents=True)
        (tmp / "empty-home").mkdir()
        self.xdg = tmp / "xdg"
        (self.xdg / "harmonic-forge").mkdir(parents=True)
        (self.xdg / "harmonic-forge" / "instance.toml").write_text(f'forge_root = "{tmp / "declared"}"\n')
        self.cmd = tmp / "cmd.sh"
        self.cmd.write_text('#!/bin/sh\n: > "$MARKERS/cmd"\nexit "${CMD_RC:-0}"\n')
        self.cmd.chmod(0o755)

    def markers(self) -> list[str]:
        names = sorted(p.name for p in self.marker_dir.iterdir())
        for p in self.marker_dir.iterdir():
            p.unlink()
        return sorted(names, key=lambda n: n == "cmd")

    def run(self, task: str, extra: dict, cwd: Path | None = None) -> subprocess.CompletedProcess:
        resolve, run = _wrapper(task)
        if task == "check":
            run = run.replace("mise run ci-check", '"$CMD"')
        else:
            run = run.replace("-- true ||", '-- "$CMD" ||').replace("; true; fi", '; "$CMD"; fi')
        env = {k: v for k, v in os.environ.items() if k not in ("HARMONIC_FORGE_ROOT", "XDG_CONFIG_HOME")}
        env.update({"HOME": str(self.tmp / "home"), "MARKERS": str(self.marker_dir), "CMD": str(self.cmd),
                    "HEAVY_SLOT_DIR": str(self.tmp / "queue")}, **extra)
        return subprocess.run(["bash", "-c", f"set -e\n{resolve}\n{run}"], cwd=cwd or self.cwd, env=env,
                              capture_output=True, text=True, timeout=30)


class Admission(unittest.TestCase):
    def test_an_idle_machine_admits(self):
        self.assertTrue(decide())

    def test_the_incident_queues_load_ten_on_eight_cores(self):
        # H2604's dry run: load past 10 on 8 cores, with cpu PSI low enough to miss.
        self.assertFalse(decide(hs.Reading(8, 10.5, 15.0, 18.8, 0.0)))

    def test_high_cpu_pressure_queues_with_cores_free(self):
        self.assertFalse(decide(hs.Reading(8, 1.0, 20.0, 70.0, 0.0)))

    def test_memory_pressure_queues(self):
        self.assertFalse(decide(hs.Reading(8, 1.0, 20.0, 1.0, 40.0)))

    def test_a_recent_admission_counts_before_load_shows_it(self):
        reading = hs.Reading(8, 1.0, 20.0, 1.0, 0.0)
        self.assertTrue(decide(reading, need=(4, 6)))
        self.assertFalse(decide(reading, [holder(age=10.0)], need=(4, 6)))

    def test_an_older_admission_is_left_to_load(self):
        self.assertTrue(decide(hs.Reading(8, 1.0, 20.0, 1.0, 0.0), [holder(age=500.0)]))

    def test_recent_memory_counts_too(self):
        self.assertFalse(decide(hs.Reading(8, 0.0, 10.0, 0.0, 0.0), [holder(age=10.0, cores=0, gb=6)], need=(1, 6)))

    def test_the_bound_admits_under_sustained_load(self):
        loaded = hs.Reading(8, 30.0, 20.0, 90.0, 0.0)
        self.assertFalse(decide(loaded, waited=599.0))
        self.assertTrue(decide(loaded, waited=600.0))

    def test_the_bound_never_bypasses_the_memory_floor(self):
        self.assertFalse(decide(hs.Reading(8, 0.0, 1.0, 0.0, 0.0), waited=100_000.0))

    def test_a_kind_bigger_than_the_machine_reaches_the_bound(self):
        config = {"kinds": {"big": {"cores": 64, "gb": 1}, "default": {"cores": 1, "gb": 1}}}
        self.assertEqual(hs.reservation("big", config), (64, 1))
        self.assertEqual(hs.reservation("unknown", config), (1, 1))
        small_idle = hs.Reading(4, 0.5, 20.0, 1.0, 0.0)
        self.assertFalse(decide(small_idle, need=(5, 6)))
        self.assertTrue(decide(small_idle, need=(5, 6), waited=600.0))

    def test_forge_tasks_go_through_admission(self):
        tasks = tomllib.loads((TOOL.parent.parent.parent / "mise.toml").read_text())["tasks"]
        # harmonic-forge#1682: the deployed copy, never the worktree's; resolved by
        # instance.resolve_forge_root, and run only when it exists.
        # Sticky-wicket PATCH: the root is read inline; only the candidate root's own
        # instance.py validates it, never a cwd-relative `tools/settings`.
        self.assertEqual(_wrapper("check")[0], _wrapper("lane3-begin")[0])
        for task, kind in (("check", "check"), ("lane3-begin", "gate")):
            resolve, run = _wrapper(task)
            self.assertIn('s = r / "tools" / "settings"; d = (s / "instance.py").is_file()', resolve)
            self.assertNotIn('"tools/settings"', resolve)
            self.assertTrue(run.startswith(f'if [ -f "$hs" ]; then python3 "$hs" run --kind {kind} '), run)
            for line in tasks[task]["run"].splitlines():
                self.assertFalse(line.strip().startswith("python3 tools/lane/heavy_slot.py"), (task, line))
        begin = tasks["lane3-begin"]["run"]
        self.assertLess(begin.index('python3 "$hs" run --kind gate'), begin.index("check_lane3_ready.py"))

    def test_the_check_wrapper_runs_the_deployed_copy_not_the_cwds(self):
        """harmonic-forge#1682 AC1: the incident. Each worktree ran its own admission
        code against the one machine-wide queue. The root is HARMONIC_FORGE_ROOT, then
        instance.toml `forge_root` (pass-1 S2), then ~/harmonic-forge."""
        with tempfile.TemporaryDirectory() as tmp:
            fx = _WrapperFixture(Path(tmp))
            cases = (("set", {"HARMONIC_FORGE_ROOT": str(fx.tmp / "root")}, "root"),
                     ("unset", {}, "home"),
                     ("instance.toml forge_root", {"XDG_CONFIG_HOME": str(fx.xdg)}, "declared"),
                     ("instance.toml forge_root, no ~/harmonic-forge",
                      {"XDG_CONFIG_HOME": str(fx.xdg), "HOME": str(fx.tmp / "empty-home")}, "declared"))
            for case, extra, expected in cases:
                with self.subTest(root=case):
                    run = fx.run("check", extra)
                    self.assertEqual(run.returncode, 0, run.stderr)
                    self.assertEqual(fx.markers(), [expected, "cmd"])
                    self.assertNotIn("WARNING", run.stderr)

    def test_no_checkout_file_runs_on_the_admission_path(self):
        """harmonic-forge#1682 sticky-wicket PATCH (pass-2 survivor): the checkout's
        instance.py and heavy_slot.py each leave a marker and exit 99 if they run. Under
        every root source, for both tasks, the deployed stub runs and neither marker
        exists; a deployed root with its own instance.py is validated by that copy."""
        poison = ("import os\nfrom pathlib import Path\n"
                  "Path(os.environ['MARKERS'], 'checkout-touched').write_text('x')\nraise SystemExit(99)\n")
        with tempfile.TemporaryDirectory() as tmp:
            fx = _WrapperFixture(Path(tmp))
            (fx.cwd / "tools" / "settings" / "instance.py").write_text(poison)
            (fx.cwd / "tools" / "lane" / "heavy_slot.py").write_text(poison)
            real = (TOOL.parent.parent / "settings" / "instance.py").read_text()
            (fx.tmp / "root" / "tools" / "settings").mkdir(parents=True)
            (fx.tmp / "root" / "tools" / "settings" / "instance.py").write_text(real)
            cases = (("HARMONIC_FORGE_ROOT, validated by its own instance.py",
                      {"HARMONIC_FORGE_ROOT": str(fx.tmp / "root")}, "root"),
                     ("instance.toml forge_root", {"XDG_CONFIG_HOME": str(fx.xdg)}, "declared"),
                     ("HOME default", {}, "home"))
            for task in ("check", "lane3-begin"):
                for case, extra, expected in cases:
                    with self.subTest(task=task, root=case):
                        run = fx.run(task, extra)
                        self.assertEqual(run.returncode, 0, run.stderr)
                        self.assertEqual(fx.markers(), [expected, "cmd"])

    def test_the_checkout_under_review_is_never_the_deployed_root(self):
        """harmonic-forge#1682 post-verdict survivors 1 and 3: the cwd is a real linked
        worktree (`git rev-parse --show-toplevel`), or a plain directory (the `pwd`
        fallback). A root that is that checkout, named directly, through a symlink, or by
        instance.toml, is refused by name for both tasks; neither its instance.py nor its
        heavy_slot.py runs, and the command runs unmanaged. A main worktree (`.git` a
        directory) is the deployed copy itself and is admitted by its own heavy_slot.py."""
        poison = ("import os\nfrom pathlib import Path\n"
                  "Path(os.environ['MARKERS'], 'checkout-touched').write_text('x')\nraise SystemExit(99)\n")
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp).resolve()
            git_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            git = ("git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
                   "-c", "core.hooksPath=/dev/null")
            subprocess.run([*git, "init", "-q", str(tmp / "main")], check=True, env=git_env)
            subprocess.run([*git, "-C", str(tmp / "main"), "commit", "-q", "--allow-empty", "-m", "i"],
                           check=True, env=git_env)
            subprocess.run([*git, "-C", str(tmp / "main"), "worktree", "add", "-q", str(tmp / "worktree")],
                           check=True, env=git_env)
            fx = _WrapperFixture(tmp)
            plain = tmp / "plain"
            for checkout in (fx.cwd, plain):
                (checkout / "tools" / "settings").mkdir(parents=True, exist_ok=True)
                (checkout / "tools" / "lane").mkdir(parents=True, exist_ok=True)
                (checkout / "tools" / "hooks").mkdir(parents=True, exist_ok=True)
                (checkout / "tools" / "settings" / "instance.py").write_text(poison)
                (checkout / "tools" / "lane" / "heavy_slot.py").write_text(poison)
            (tmp / "link").symlink_to(fx.cwd)
            (tmp / "xdg-checkout" / "harmonic-forge").mkdir(parents=True)
            (tmp / "xdg-checkout" / "harmonic-forge" / "instance.toml").write_text(f'forge_root = "{fx.cwd}"\n')
            (tmp / "main" / "tools" / "lane").mkdir(parents=True)
            (tmp / "main" / "tools" / "hooks").mkdir(parents=True)
            (tmp / "main" / "tools" / "lane" / "heavy_slot.py").write_text(_WrapperFixture.STUB.format(name="main"))
            ceiling = {"GIT_CEILING_DIRECTORIES": str(tmp)}
            cases = (("HARMONIC_FORGE_ROOT", {"HARMONIC_FORGE_ROOT": str(fx.cwd)}, fx.cwd),
                     ("through a symlink", {"HARMONIC_FORGE_ROOT": str(tmp / "link")}, fx.cwd),
                     ("instance.toml forge_root", {"XDG_CONFIG_HOME": str(tmp / "xdg-checkout")}, fx.cwd),
                     ("not a git checkout (pwd)", {"HARMONIC_FORGE_ROOT": str(plain), **ceiling}, plain))
            for task in ("check", "lane3-begin"):
                for case, extra, cwd in cases:
                    with self.subTest(task=task, root=case):
                        run = fx.run(task, {**extra, "CMD_RC": "7"}, cwd=cwd)
                        self.assertEqual(run.returncode, 7, run.stderr)
                        self.assertEqual(fx.markers(), ["cmd"])
                        self.assertEqual(run.stderr.count(
                            "heavy-slot: WARNING: deployed heavy_slot.py not found (forge root refused: "), 1, run.stderr)
                        self.assertIn("is the checkout under review", run.stderr)
                with self.subTest(task=task, root="main worktree"):
                    run = fx.run(task, {"HARMONIC_FORGE_ROOT": str(tmp / "main")}, cwd=tmp / "main")
                    self.assertEqual(run.returncode, 0, run.stderr)
                    self.assertEqual(fx.markers(), ["main", "cmd"])
                    self.assertNotIn("WARNING", run.stderr)

    def test_a_relative_instance_toml_forge_root_is_refused_by_name(self):
        """harmonic-forge#1682 post-verdict survivor 2: a relative (or non-string)
        instance.toml `forge_root` is refused by name for both tasks and the command runs
        unmanaged; ~/harmonic-forge, which exists, is never silently used in its place."""
        with tempfile.TemporaryDirectory() as tmp:
            fx = _WrapperFixture(Path(tmp))
            toml = fx.xdg / "harmonic-forge" / "instance.toml"
            for value in ('"declared"', "7"):
                toml.write_text(f"forge_root = {value}\n")
                for task in ("check", "lane3-begin"):
                    with self.subTest(task=task, forge_root=value):
                        run = fx.run(task, {"XDG_CONFIG_HOME": str(fx.xdg), "CMD_RC": "7"})
                        self.assertEqual(run.returncode, 7, run.stderr)
                        self.assertEqual(fx.markers(), ["cmd"])
                        self.assertIn(f"forge root refused: {toml} forge_root ", run.stderr)
                        self.assertIn("is not an absolute path", run.stderr)

    def _missing(self, task):
        """harmonic-forge#1682 pass-1 S1: a missing deployed copy runs the command
        unmanaged with one named warning and keeps its exit code."""
        with tempfile.TemporaryDirectory() as tmp:
            fx = _WrapperFixture(Path(tmp))
            cases = (("no heavy_slot.py at the root", {"HARMONIC_FORGE_ROOT": str(fx.tmp / "bare")}),
                     ("no root at all", {"HOME": str(fx.tmp / "empty-home")}))
            for case, extra in cases:
                with self.subTest(case=case):
                    run = fx.run(task, {**extra, "CMD_RC": "7"})
                    self.assertEqual(run.returncode, 7, run.stderr)
                    self.assertEqual(fx.markers(), ["cmd"])
                    self.assertEqual(run.stderr.count("heavy-slot: WARNING: deployed heavy_slot.py not found"), 1,
                                     run.stderr)

    def test_a_missing_deployed_copy_runs_check_unmanaged_with_a_warning(self):
        self._missing("check")

    def test_a_missing_deployed_copy_runs_lane3_begin_unmanaged_with_a_warning(self):
        self._missing("lane3-begin")

    def test_the_measured_reservations_apply_on_eight_cores(self):
        self.assertEqual(hs.reservation("check", CONFIG), (5, 6))
        self.assertEqual(hs.reservation("e2e", CONFIG), (5, 6))

    def test_check_full_never_reserves_less_than_the_check_it_contains(self):
        check, full = hs.reservation("check", CONFIG), hs.reservation("check-full", CONFIG)
        self.assertGreaterEqual(full[0], check[0])
        self.assertGreaterEqual(full[1], check[1])

    def test_the_floor_counts_what_was_just_promised(self):
        ok, why = hs.decide((4, 6), hs.Reading(8, 12.0, 9.0, 20.0, 0.0), [holder(age=10.0, gb=8)], 10_000.0, CONFIG, 600.0)
        self.assertFalse(ok)
        self.assertTrue(why.startswith("memory floor"), why)

    def test_an_older_job_is_not_counted_against_memory_twice(self):
        # MemAvailable already excludes what a running job uses: 13 GB is 13 GB free.
        self.assertTrue(decide(hs.Reading(8, 0.5, 13.0, 1.0, 0.0), [holder(age=5000.0, gb=8)]))

    def test_the_real_readings_are_parsed(self):
        pages = {"/proc/loadavg": "3.50 2.00 1.00 1/100 200\n", "/proc/meminfo": "MemTotal: 9 kB\nMemAvailable: 2097152 kB\n",
                 "/proc/pressure/cpu": "some avg10=12.50 avg60=1.00 avg300=1.00 total=1\n",
                 "/proc/pressure/memory": "some avg10=7.25 avg60=1.00 avg300=1.00 total=1\n"}
        with mock.patch.object(hs.Path, "read_text", lambda path, *a, **k: pages[str(path)]), \
                mock.patch.object(hs.os, "cpu_count", lambda: 8):
            self.assertEqual(hs.read_system(), hs.Reading(8, 3.5, 2.0, 12.5, 7.25))

    def test_absent_memory_is_not_zero_free(self):
        pages = {"/proc/loadavg": "3.50 2.00 1.00 1/100 200\n", "/proc/meminfo": "MemTotal: 9 kB\n"}
        with mock.patch.object(hs.Path, "read_text", lambda path, *a, **k: pages[str(path)]), \
                self.assertRaises(ValueError):
            hs.read_system()

    def test_absent_pressure_reads_as_none(self):
        def missing(path, *a, **k):
            raise OSError(str(path))

        with mock.patch.object(hs.Path, "read_text", missing):
            self.assertIsNone(hs._psi("cpu"))

    def test_a_missing_pressure_file_reads_as_none_and_still_decides(self):
        self.assertTrue(decide(hs.Reading(8, 0.5, 20.0, None, None)))


class Real(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # harmonic-forge#1634: one class for every waiter here, whatever repo the
        # suite runs from, so these tests stay about arrival order.
        pinned = mock.patch.dict(os.environ, {"HEAVY_SLOT_PRIORITY": "normal"})
        pinned.start()
        self.addCleanup(pinned.stop)
        self.env = {**os.environ, "HEAVY_SLOT_DIR": self.tmp.name}
        self.env.pop("CI", None)
        self.env.pop("HEAVY_SLOT_DISABLE", None)
        self.state = Path(self.tmp.name)
        # Real processes and locks, but an idle reading: these tests are not about the
        # machine, and a busy one queued them until their waits ran out.
        self.tool = str(self.state / "drive.py")
        Path(self.tool).write_text(
            f"import sys, time\nsys.path.insert(0, {str(TOOL.parent)!r})\nimport heavy_slot as hs\n"
            "idle = lambda: hs.Reading(8, 0.5, 20.0, 1.0, 0.0)\n"
            "hs.read_system = idle\nhs._admit.__defaults__ = (idle, time.sleep, time.time)\n"
            "raise SystemExit(hs.main(sys.argv[1:]))\n")

    def _run(self, *cmd, env=None, **kw):
        return subprocess.run([sys.executable, self.tool, *cmd], env=env or self.env, text=True,
                              capture_output=True, timeout=60, **kw)

    @contextlib.contextmanager
    def _managed(self):
        """This test's state, with the suite's own unmanaged switches off."""
        with mock.patch.dict(os.environ, {"HEAVY_SLOT_DIR": self.tmp.name}):
            os.environ.pop("HEAVY_SLOT_DISABLE", None)
            os.environ.pop("CI", None)
            yield

    def _holders(self):
        return list((self.state / "holders").glob("*.json"))

    def test_the_exit_code_passes_through(self):
        self.assertEqual(self._run("run", "--kind", "kill", "--label", "t", "--", "sh", "-c", "exit 7").returncode, 7)

    def test_a_slot_is_released_when_the_command_ends(self):
        self._run("run", "--kind", "kill", "--label", "t", "--", "true")
        self.assertEqual(self._holders(), [])

    def test_a_nested_run_re_enters_and_does_not_wait(self):
        inner = f"{sys.executable} {self.tool} run --kind kill --label inner -- true"
        out = self._run("run", "--kind", "kill", "--label", "outer", "--", "sh", "-c", inner)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("runs under kill outer", out.stderr)

    def test_a_sibling_is_not_an_ancestor(self):
        first = subprocess.Popen([sys.executable, self.tool, "run", "--kind", "kill", "--label", "a", "--",
                                  "sleep", "30"], env=self.env, stderr=subprocess.DEVNULL)
        self.addCleanup(first.kill)
        for _ in range(100):
            if self._holders():
                break
            time.sleep(0.1)
        record = json.loads(self._holders()[0].read_text())
        self.assertEqual(record["kind"], "kill")
        sys.path.insert(0, str(TOOL.parent))
        os.environ["HEAVY_SLOT_DIR"] = self.tmp.name
        self.addCleanup(os.environ.pop, "HEAVY_SLOT_DIR", None)
        self.assertIsNone(hs._ancestor_holder(self.state))

    def test_a_killed_holder_releases_at_once(self):
        child = subprocess.Popen([sys.executable, self.tool, "run", "--kind", "kill", "--label", "a", "--",
                                  "sleep", "30"], env=self.env, stderr=subprocess.DEVNULL)
        for _ in range(100):
            if self._holders():
                break
            time.sleep(0.1)
        self.assertTrue(self._holders())
        child.send_signal(signal.SIGKILL)
        child.wait()
        self.assertEqual(hs.live_holders(self.state), [])

    def test_a_dead_ticket_is_skipped(self):
        tickets = self.state / "tickets"
        tickets.mkdir(parents=True)
        (tickets / "00000000000000000001-1.ticket").touch()  # nobody holds its flock
        self.assertEqual(hs._tickets(self.state), [])

    def test_first_come_first_served(self):
        tickets = self.state / "tickets"
        tickets.mkdir(parents=True)
        early = tickets / "00000000000000000001-1.ticket"
        handle = open(early, "a+")
        self.addCleanup(handle.close)
        hs.fcntl.flock(handle, hs.fcntl.LOCK_EX)
        admitted, clock, slept = [], [1000.0], []

        def stop_after_first(_seconds):
            slept.append(_seconds)
            raise TimeoutError

        with self.assertRaises(TimeoutError):
            admitted.append(hs._admit("kill", "late", self.state, CONFIG,
                                      read=lambda: IDLE, sleep=stop_after_first, clock=lambda: clock[0]))
        self.assertEqual(admitted, [])

    def test_a_wrong_shaped_record_is_skipped_and_the_command_runs(self):
        holders = self.state / "holders"
        holders.mkdir(parents=True)
        for name, body in (("a", "[]"), ("b", "null"), ("c", '{"cores": "5", "gb": 1, "admitted_at": 1}')):
            (holders / f"{name}.json").write_text(body)
        # A record whose lock is held is live: skipped and kept, however wrong its shape.
        locked = open(holders / "c.lock", "a+")
        self.addCleanup(locked.close)
        hs.fcntl.flock(locked, hs.fcntl.LOCK_EX)
        out = self._run("run", "--kind", "kill", "--label", "t", "--", "sh", "-c", "exit 3")
        self.assertEqual(out.returncode, 3, out.stderr)
        self.assertNotIn("unmanaged", out.stderr)
        self.assertEqual([p.name for p in self._holders()], ["c.json"])
        self.assertTrue((self.state / "holders" / "c.lock").exists())

    def test_a_config_of_the_wrong_type_warns_and_runs(self):
        config = dict(CONFIG, kinds={"default": {"cores": "5", "gb": 1}})
        with self._managed(), \
                mock.patch.object(hs, "load_config", lambda: config), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            with hs.slot("kill", "t"):
                ran = True
        self.assertTrue(ran)
        self.assertIn("unmanaged", err.getvalue())

    def test_no_memory_reading_warns_and_runs(self):
        real = hs.Path.read_text

        def fake(path, *args, **kwargs):
            return "MemTotal: 1 kB\n" if str(path) == "/proc/meminfo" else real(path, *args, **kwargs)

        with self._managed(), \
                mock.patch.object(hs.Path, "read_text", fake), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            with hs.slot("kill", "t"):
                ran = True
        self.assertTrue(ran)
        self.assertIn("MemAvailable", err.getvalue())

    def test_admission_waits_for_the_guard(self):
        with hs._guard(self.state):
            child = subprocess.Popen([sys.executable, self.tool, "run", "--kind", "kill", "--label", "a", "--", "true"],
                                     env=self.env, stderr=subprocess.DEVNULL)
            self.addCleanup(child.kill)
            time.sleep(1.5)
            self.assertIsNone(child.poll(), "admitted while another decision held the guard")
            self.assertEqual(self._holders(), [])
        self.assertEqual(child.wait(30), 0)

    def test_sigterm_reaches_the_job(self):
        mark = self.state / "got-term"
        job = f"trap 'touch {mark}; exit 0' TERM; sleep 30 & wait"
        child = subprocess.Popen([sys.executable, self.tool, "run", "--kind", "kill", "--label", "a", "--", "sh", "-c", job],
                                 env=self.env, stderr=subprocess.DEVNULL)
        self.addCleanup(child.kill)
        for _ in range(100):
            if self._holders():
                break
            time.sleep(0.1)
        time.sleep(0.5)
        child.send_signal(signal.SIGTERM)
        child.wait(20)
        self.assertTrue(mark.exists())

    def test_the_wait_is_bounded_on_the_live_path(self):
        loaded, now, slept = hs.Reading(8, 30.0, 20.0, 90.0, 0.0), [1000.0], []

        def sleep(seconds):
            slept.append(seconds)
            now[0] += seconds
            if len(slept) > 100:
                raise TimeoutError

        with contextlib.redirect_stderr(io.StringIO()) as err:
            holder, handle = hs._admit("kill", "t", self.state, CONFIG, read=lambda: loaded,
                                       sleep=sleep, clock=lambda: now[0])
        self.addCleanup(handle.close)
        self.assertEqual(holder["kind"], "kill")
        self.assertGreaterEqual(sum(slept), CONFIG["limits"]["max_wait_seconds"])
        self.assertIn("waiting on", err.getvalue())
        self.assertIn("load 30.0/8", err.getvalue())

    def test_two_waiters_past_the_bound_do_not_start_together(self):
        loaded = hs.Reading(8, 10.5, 40.0, 18.8, 0.0)
        for age, admitted in ((5.0, False), (121.0, False), (599.0, False), (601.0, True)):
            with self.subTest(age=age):
                self.assertEqual(hs.decide((5, 6), loaded, [holder(age=age, cores=5, gb=6)],
                                           10_000.0, CONFIG, 700.0)[0], admitted)

    def _running(self, label):
        """A real job holding its slot, with an idle reading."""
        child = subprocess.Popen([sys.executable, self.tool, "run", "--kind", "kill", "--label", label, "--",
                                  "sleep", "30"], env=self.env, stderr=subprocess.DEVNULL)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        for _ in range(100):
            if self._holders():
                return child
            time.sleep(0.1)
        self.fail("the job never held its slot")

    def test_a_second_job_starts_while_the_first_runs(self):
        self._running("first")
        out = self._run("run", "--kind", "kill", "--label", "second", "--", "true")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotIn("waiting on", out.stderr)
        self.assertEqual(list((self.state / "tickets").glob("*.ticket")), [])

    def test_the_wait_line_comes_once_a_minute_and_names_the_holder(self):
        self._running("first")
        loaded, now, slept = hs.Reading(8, 30.0, 20.0, 90.0, 0.0), [time.time()], []

        def sleep(seconds):
            slept.append(seconds)
            now[0] += seconds
            if sum(slept) >= 300:
                raise TimeoutError

        with self._managed(), contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(TimeoutError):
            hs._admit("kill", "t", self.state, CONFIG, read=lambda: loaded, sleep=sleep, clock=lambda: now[0])
        lines = [line for line in err.getvalue().splitlines() if "waiting on" in line]
        self.assertEqual(len(lines), 5)
        self.assertTrue(all("kill first" in line for line in lines), lines)

    def test_ci_runs_unmanaged(self):
        out = self._run("run", "--kind", "check", "--label", "t", "--", "true", env={**self.env, "CI": "true"})
        self.assertEqual(out.returncode, 0)
        self.assertIn("unmanaged", out.stderr)
        self.assertFalse((self.state / "holders").exists())

    def test_the_test_switch_runs_unmanaged_and_says_so(self):
        out = self._run("run", "--kind", "check", "--label", "t", "--", "true",
                        env={**self.env, "HEAVY_SLOT_DISABLE": "1"})
        self.assertEqual(out.returncode, 0)
        self.assertIn("HEAVY_SLOT_DISABLE: running check t unmanaged", out.stderr)
        self.assertFalse((self.state / "holders").exists())

    def test_broken_state_warns_and_runs(self):
        blocked = self.state / "file"
        blocked.write_text("")
        out = self._run("run", "--kind", "check", "--label", "t", "--", "sh", "-c", "exit 3",
                        env={**self.env, "HEAVY_SLOT_DIR": str(blocked)})
        self.assertEqual(out.returncode, 3)
        self.assertIn("WARNING", out.stderr)

    def test_status_prints_readings(self):
        out = self._run("status")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("MemAvailable", out.stdout)


import heavy_slot_rank as rank  # noqa: E402


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


class Priority(unittest.TestCase):
    """harmonic-forge#1634: waiters rank by repo class, then arrival, high first, D13."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        cleared = mock.patch.dict(os.environ, {})
        cleared.start()
        self.addCleanup(cleared.stop)
        for name in ("HEAVY_SLOT_PRIORITY", "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"):
            os.environ.pop(name, None)
        self.state = self.root / "state"
        (self.state / "tickets").mkdir(parents=True)
        # A stand-in forge checkout with one worktree, and another repo.
        self.forge = self.root / "forge"
        self.forge.mkdir()
        _git("init", "-q", cwd=self.forge)
        _git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "c",
             cwd=self.forge)
        self.forge_wt = self.root / "forge-wt"
        _git("worktree", "add", "-q", "-b", "wt", str(self.forge_wt), cwd=self.forge)
        self.other = self.root / "client"
        self.other.mkdir()
        _git("init", "-q", cwd=self.other)
        self.plain = self.root / "plain"
        self.plain.mkdir()

    def klass(self, cwd, env=None):
        return rank.priority_class(cwd, env if env is not None else dict(os.environ),
                                   forge_checkout=self.forge)

    def ticket(self, arrived, pid, klass=None):
        """A held ticket named as `_admit` names one; no class is the old format."""
        name = f"{int(arrived * 1e9):020d}-{pid}" + (f"-{klass}" if klass else "") + ".ticket"
        path = self.state / "tickets" / name
        handle = open(path, "a+")
        self.addCleanup(handle.close)
        hs.fcntl.flock(handle, hs.fcntl.LOCK_EX)
        return path

    def test_tc1_class_comes_from_the_repo(self):
        self.assertEqual(self.klass(self.forge), "normal")
        self.assertEqual(self.klass(self.forge_wt), "normal")
        self.assertEqual(self.klass(self.other), "high")
        self.assertEqual(self.klass(self.plain), "high")
        self.assertEqual(self.klass(self.root / "missing"), "high")
        for value, cwd in (("high", self.forge), ("normal", self.other)):
            with self.subTest(override=value):
                self.assertEqual(self.klass(cwd, {**os.environ, "HEAVY_SLOT_PRIORITY": value}), value)
        self.assertEqual(self.klass(self.other, {**os.environ, "HEAVY_SLOT_PRIORITY": "urgent"}), "high")

    def test_tc1_a_git_dir_in_the_environment_does_not_merge_repos(self):
        env = {**os.environ, "GIT_DIR": str(self.other / ".git")}
        self.assertEqual(self.klass(self.forge, env), "normal")
        self.assertEqual(self.klass(self.other, env), "high")

    def test_tc1_this_checkout_is_normal_with_the_real_resolver(self):
        here = Path(__file__).resolve().parents[2]
        if rank._common_dir(here, dict(os.environ)) is None:
            # A sandbox that hides the worktree's git dir (it sits under $HOME)
            # cannot resolve this checkout at all; the fixture-forge tests above
            # cover the resolver there.
            self.skipTest("this checkout's git common dir is not reachable here")
        self.assertEqual(rank.priority_class(here, dict(os.environ)), "normal")

    def test_tc1_a_ceiling_inside_the_forge_does_not_rank_it_high(self):
        sub = self.forge / "sub"
        sub.mkdir()
        env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(self.forge)}
        self.assertEqual(self.klass(sub, env), "normal")

    def test_tc1_an_undecodable_git_answer_is_high_not_an_escape(self):
        answers = iter([subprocess.CompletedProcess([], 0, b"/caf\xe9/.git\n", b""),
                        subprocess.CompletedProcess([], 0, b"/srv/forge/.git\n", b"")])
        with mock.patch.object(rank.subprocess, "run", side_effect=lambda *a, **k: next(answers)):
            self.assertEqual(rank.priority_class(self.other, dict(os.environ),
                                                 forge_checkout=self.forge), "high")
        with mock.patch.object(rank, "_common_dir", side_effect=RuntimeError("boom")):
            self.assertEqual(self.klass(self.other), "high")

    def test_tc7_the_holder_and_the_waiting_note_carry_the_class(self):
        loaded, now = hs.Reading(8, 30.0, 20.0, 90.0, 0.0), [10_000.0]

        def sleep(seconds):
            now[0] += seconds
            if now[0] > 10_000.0 + 120:
                raise TimeoutError

        with mock.patch.dict(os.environ, {"HEAVY_SLOT_PRIORITY": "high"}), \
                contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(TimeoutError):
            hs._admit("kill", "noted", self.state, CONFIG, read=lambda: loaded,
                      sleep=sleep, clock=lambda: now[0])
        self.assertIn("[high]", err.getvalue())
        with mock.patch.dict(os.environ, {"HEAVY_SLOT_PRIORITY": "high"}), \
                contextlib.redirect_stderr(io.StringIO()):
            holder, handle = hs._admit("kill", "held", self.state, CONFIG, read=lambda: IDLE,
                                       sleep=lambda _s: None, clock=lambda: 20_000.0)
        self.addCleanup(handle.close)
        self.assertEqual(holder["class"], "high")
        env = {**os.environ, "HEAVY_SLOT_DIR": str(self.state)}
        out = subprocess.run([sys.executable, str(TOOL), "status"], env=env, text=True,
                             capture_output=True, timeout=60)
        self.assertRegex(out.stdout, r"run high \S+ kill held")

    def test_tc2_a_later_high_ticket_is_the_head(self):
        early = self.ticket(1000.0, 1, "normal")
        late = self.ticket(1100.0, 2, "high")
        self.assertEqual(hs._queue(self.state, 1200.0, CONFIG), [late, early])

    def test_tc3_arrival_order_within_a_class(self):
        for klass in ("high", "normal"):
            with self.subTest(klass=klass):
                for path in (self.state / "tickets").glob("*"):
                    path.unlink()
                a = self.ticket(1000.0, 1, klass)
                b = self.ticket(1050.0, 2, klass)
                self.assertEqual(hs._queue(self.state, 1100.0, CONFIG), [a, b])

    def test_d13_an_aged_normal_ticket_never_outranks_a_high_one(self):
        """harmonic-forge#1679, operator D13: no age lets a normal ticket pass a live high one."""
        early = self.ticket(1000.0, 1, "normal")
        late = self.ticket(1500.0, 2, "high")
        for now in (1199.0, 2201.0, 100_000.0):
            with self.subTest(now=now):
                self.assertEqual(hs._queue(self.state, now, CONFIG), [late, early])

    def test_d13_the_live_incident_admits_no_normal_job(self):
        """harmonic-forge#1679's timeline: our normal ticket is named first (like
        1654), another normal one at 468 and a high one at 1310. An idle machine
        still admits no normal job while the high ticket is live."""
        self.ticket(468.0, 1678, "normal")
        self.ticket(1310.0, 2933, "high")
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds
            if now[0] > 3000.0:
                raise TimeoutError

        with mock.patch.dict(os.environ, {"HEAVY_SLOT_PRIORITY": "normal"}), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(TimeoutError):
            hs._admit("check", "harmonic-forge-1654-impl", self.state, CONFIG, read=lambda: IDLE,
                      sleep=sleep, clock=lambda: now[0])
        self.assertEqual(list((self.state / "holders").glob("*.json")), [])

    def test_tc5_a_high_head_below_the_memory_floor_is_not_admitted(self):
        starved = hs.Reading(8, 0.5, 1.0, 1.0, 0.0)
        self.assertFalse(hs.decide((2, 4), starved, [], 10_000.0, CONFIG, 10_000.0)[0])

    def test_tc6_an_old_format_ticket_is_normal_and_a_dead_one_is_removed(self):
        old = self.ticket(1.0, 1)
        self.assertEqual(old.name, "00000000001000000000-1.ticket")
        self.assertEqual(rank.parse_ticket(old.name)[0], "normal")
        dead = self.state / "tickets" / "00000000003000000000-3-high.ticket"
        dead.touch()  # nobody holds its flock
        self.assertEqual(hs._queue(self.state, 4.0, CONFIG), [old])
        self.assertFalse(dead.exists())

    def test_tc7_status_shows_class_and_age(self):
        self.ticket(time.time() - 30, 1, "normal")
        env = {**os.environ, "HEAVY_SLOT_DIR": str(self.state)}
        out = subprocess.run([sys.executable, str(TOOL), "status"], env=env, text=True,
                             capture_output=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertRegex(out.stdout, r"wait normal 3\ds")

    def test_tc8_the_overdue_start_goes_to_the_ranked_head_only(self):
        """Both waiters are past max_wait_seconds; only the ranked head starts."""
        loaded = hs.Reading(8, 30.0, 20.0, 90.0, 0.0)
        # A high ticket named at a later injected-clock value than ours: arrival
        # (name) order would start ours, the ranked queue never does.
        self.ticket(10_000.5, 1, "high")
        now = [10_000.0]

        def sleep(seconds):
            now[0] += seconds
            if now[0] > 10_000.0 + 2 * CONFIG["limits"]["max_wait_seconds"]:
                raise TimeoutError

        with mock.patch.dict(os.environ, {"HEAVY_SLOT_PRIORITY": "normal"}), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(TimeoutError):
            hs._admit("kill", "late-normal", self.state, CONFIG, read=lambda: loaded,
                      sleep=sleep, clock=lambda: now[0])
        self.assertEqual(list((self.state / "holders").glob("*.json")), [])

    # The sticky-wicket patch (harmonic-forge#1634): the name is the only carrier.

    def test_k1_old_and_new_readers_agree_on_the_head(self):
        """An earlier new-format normal ticket and a later old-format one: the
        ranked head is the name-order head that old code also picks."""
        new = self.ticket(1000.0, 7, "normal")
        old = self.ticket(1001.0, 2)
        names = sorted(p.name for p in (self.state / "tickets").glob("*.ticket"))
        self.assertEqual(hs._queue(self.state, 1002.0, CONFIG)[0], new)
        self.assertEqual(new.name, names[0])
        self.assertEqual(hs._queue(self.state, 1002.0, CONFIG), [new, old])

    def test_k1_all_normal_tickets_rank_in_name_order(self):
        import random
        rng = random.Random(1634)
        for trial in range(40):
            with self.subTest(trial=trial):
                for path in (self.state / "tickets").glob("*"):
                    path.unlink()
                for _ in range(rng.randint(1, 8)):
                    arrived = round(rng.uniform(0.0, 2400.0), 3)
                    self.ticket(arrived, rng.randint(1, 99_999), rng.choice(["normal", None]))
                now = rng.uniform(0.0, 2400.0)
                queue = hs._queue(self.state, now, CONFIG)
                self.assertEqual([p.name for p in queue], sorted(p.name for p in queue))

    def test_k2_a_waiting_ticket_is_named_from_the_clock_and_has_no_body(self):
        loaded, now, seen = hs.Reading(8, 30.0, 20.0, 90.0, 0.0), [10_000.0], []

        def sleep(_seconds):
            seen.extend((p.name, p.stat().st_size) for p in (self.state / "tickets").glob("*.ticket"))
            raise TimeoutError

        with mock.patch.dict(os.environ, {"HEAVY_SLOT_PRIORITY": "high"}), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(TimeoutError):
            hs._admit("kill", "waiting", self.state, CONFIG, read=lambda: loaded,
                      sleep=sleep, clock=lambda: now[0])
        self.assertEqual(seen, [(f"{int(10_000.0 * 1e9):020d}-{os.getpid()}-high.ticket", 0)])

    def test_k3_parse_ticket_is_total(self):
        cases = {
            "x-1-high.ticket": ("high", None),
            "1-1-urgent.ticket": ("normal", 1e-9),
            "9" * 40 + "-1.ticket": ("normal", int("9" * 40) / 1e9),
            "9" * 400 + "-1-normal.ticket": ("normal", None),
            "9" * 5000 + "-1.ticket": ("normal", None),
            "00000000000000000001-1.ticket": ("normal", 1e-9),
            "00000000000000000001-1-high.ticket": ("high", 1e-9),
            "garbage": ("normal", None),
            "": ("normal", None),
        }
        for name, expected in cases.items():
            with self.subTest(name=name[:30]):
                self.assertEqual(rank.parse_ticket(name), expected)

    def test_k4_a_failing_ranking_falls_back_to_name_order(self):
        later_high = self.ticket(20_000.5, 1, "high")  # later in name order than ours
        with mock.patch.object(rank, "rank_key", side_effect=RuntimeError("boom")):
            self.assertEqual(hs._queue(self.state, 20_001.0, CONFIG), [later_high])
            with mock.patch.dict(os.environ, {"HEAVY_SLOT_PRIORITY": "normal"}), \
                    contextlib.redirect_stderr(io.StringIO()):
                holder, handle = hs._admit("kill", "head", self.state, CONFIG, read=lambda: IDLE,
                                           sleep=lambda _s: self.fail("the name-order head waited"),
                                           clock=lambda: 20_000.0)
            handle.close()
            # slot() names its ticket from the real clock, after every fixture;
            # with nothing else queued it is the name-order head.
            later_high.unlink()
            for path in (self.state / "holders").glob("*"):
                path.unlink()
            env = {"HEAVY_SLOT_DIR": str(self.state), "HEAVY_SLOT_PRIORITY": "normal"}
            with mock.patch.dict(os.environ, env), mock.patch.object(hs, "decide", return_value=(True, "test")), \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                os.environ.pop("CI", None)
                os.environ.pop("HEAVY_SLOT_DISABLE", None)
                with hs.slot("kill", "managed"):
                    pass
        self.assertEqual(holder["label"], "head")
        self.assertNotIn("unmanaged", err.getvalue())
        self.assertIn("admitted kill managed", err.getvalue())

    def test_the_head_is_admitted_on_its_first_poll(self):
        """harmonic-forge#1682 AC4: guards head admission. It does not reproduce the
        version split (the wrapper test does); it passes on main as well."""
        self.ticket(20_000.5, 1, "normal")  # same class, later arrival: behind ours
        self.ticket(20_001.0, 2, "normal")
        sleeps: list = []
        env = {"HEAVY_SLOT_DIR": str(self.state), "HEAVY_SLOT_PRIORITY": "normal"}
        with mock.patch.dict(os.environ, env), contextlib.redirect_stderr(io.StringIO()):
            holder, handle = hs._admit("kill", "head", self.state, CONFIG, read=lambda: IDLE,
                                       sleep=lambda s: (sleeps.append(s), self.fail("the head waited")),
                                       clock=lambda: 20_000.0)
        handle.close()
        self.assertEqual(holder["label"], "head")
        self.assertEqual(sleeps, [])

    def test_d56_two_admissions_in_one_process_at_one_clock_reading_are_both_managed(self):
        """The same pid, class and nanosecond must not share a ticket: the second
        admission's lock would fail and its command would run unmanaged."""
        go, results, tickets = threading.Event(), {}, self.state / "tickets"

        def admit(label):
            try:
                results[label] = hs._admit("kill", label, self.state, CONFIG, read=lambda: IDLE,
                                           sleep=lambda _s: time.sleep(0.01), clock=lambda: 20_000.0)
            except Exception as exc:  # noqa: BLE001 -- recorded and asserted on below
                results[label] = exc

        def wait_for(count):
            deadline = time.monotonic() + 10
            while len(list(tickets.glob("*.ticket"))) < count and time.monotonic() < deadline:
                time.sleep(0.01)
            return sorted(p.name for p in tickets.glob("*.ticket"))

        threads = [threading.Thread(target=admit, args=(label,), daemon=True) for label in ("first", "second")]
        with mock.patch.dict(os.environ, {"HEAVY_SLOT_PRIORITY": "normal"}), \
                mock.patch.object(hs, "decide", side_effect=lambda *_a: (go.is_set(), "test")), \
                contextlib.redirect_stderr(io.StringIO()):
            threads[0].start()
            wait_for(1)
            threads[1].start()
            names = wait_for(2)
            go.set()
            for thread in threads:
                thread.join(timeout=10)
        ns = int(20_000.0 * 1e9)
        self.assertEqual(names, [f"{ns:020d}-{os.getpid()}-normal.ticket",
                                 f"{ns + 1:020d}-{os.getpid()}-normal.ticket"])
        for label in ("first", "second"):
            with self.subTest(label=label):
                self.assertIsInstance(results.get(label), tuple, results.get(label))
                holder, handle = results[label]
                handle.close()
                self.assertEqual(holder["label"], label)
        self.assertEqual(list(tickets.glob("*.ticket")), [])


class TicketCleanup(unittest.TestCase):
    """harmonic-forge#1657: _admit unlinks its ticket while it still holds the flock."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name).resolve() / "state"
        (self.state / "tickets").mkdir(parents=True)
        priority = mock.patch.dict(os.environ, {"HEAVY_SLOT_PRIORITY": "normal"})
        priority.start()
        self.addCleanup(priority.stop)

    def admit(self):
        with mock.patch.object(hs, "decide", return_value=(True, "test")), \
                contextlib.redirect_stderr(io.StringIO()):
            _holder, handle = hs._admit("kill", "t", self.state, CONFIG, read=lambda: IDLE,
                                        sleep=lambda _s: self.fail("admission waited"),
                                        clock=lambda: 20_000.0)
        handle.close()

    def test_tc1_a_reaper_between_cleanup_steps_never_costs_a_same_name_replacement(self):
        real_new_ticket, ns, seen = hs._new_ticket, int(20_000.0 * 1e9), {}

        class Proxy:
            """The real ticket handle; its close() reaps, then re-admits on the freed name."""

            def __init__(self, handle):
                self.handle = handle

            def fileno(self):
                return self.handle.fileno()

            def close(self):
                self.handle.close()
                with hs._guard(seen["state"]):
                    hs._tickets(seen["state"])
                    path, handle = real_new_ticket(seen["state"], ns, os.getpid(), "normal")
                hs.fcntl.flock(handle, hs.fcntl.LOCK_EX | hs.fcntl.LOCK_NB)
                seen["replacement"], seen["replacement_handle"] = path, handle

        def new_ticket(state, arrived_ns, pid, klass):
            path, handle = real_new_ticket(state, arrived_ns, pid, klass)
            seen["state"], seen["ticket"] = state, path
            return path, Proxy(handle)

        with mock.patch.object(hs, "_new_ticket", side_effect=new_ticket):
            self.admit()
        self.addCleanup(seen["replacement_handle"].close)
        # A replacement that stepped to ns+1 survives either order; only the same name is the window.
        self.assertEqual(seen["replacement"], seen["ticket"])
        # exists() first: _try_flock's a+ open would recreate a missing path.
        self.assertTrue(seen["replacement"].exists())
        self.assertEqual(hs._probe(seen["replacement"]), "live")

    def test_tc1b_a_failed_unlink_still_closes_the_ticket_handle(self):
        real_new_ticket, real_unlink, seen = hs._new_ticket, Path.unlink, {}

        def new_ticket(state, arrived_ns, pid, klass):
            path, handle = real_new_ticket(state, arrived_ns, pid, klass)
            seen["ticket"], seen["handle"] = path, handle
            return path, handle

        def unlink(path, missing_ok=False):
            if path.suffix == ".ticket":
                raise PermissionError(13, "injected", str(path))
            return real_unlink(path, missing_ok=missing_ok)

        def read():  # leaves the wait before any holder lock is opened
            raise RuntimeError("interrupted")

        with mock.patch.object(hs, "_new_ticket", side_effect=new_ticket), \
                mock.patch.object(Path, "unlink", unlink), \
                contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(PermissionError):
            hs._admit("kill", "t", self.state, CONFIG, read=read,
                      sleep=lambda _s: self.fail("admission waited"), clock=lambda: 20_000.0)
        self.assertTrue(seen["handle"].closed)
        # The leftover path holds no lock, so the next scan reaps it as dead.
        self.assertEqual(hs._probe(seen["ticket"]), "dead")


class ThreeValuedProbe(unittest.TestCase):
    """harmonic-forge#1673: a probe that cannot tell is never read as dead or as held."""

    setUp = TicketCleanup.setUp
    admit = TicketCleanup.admit

    def deny_open(self, denied):
        """os.open raises PermissionError for the paths `denied(path, flags)` names."""
        real_open = os.open

        def fake(path, flags, *args, **kwargs):
            if denied(Path(path), flags):
                raise PermissionError(13, "injected", str(path))
            return real_open(path, flags, *args, **kwargs)

        return mock.patch.object(hs.os, "open", fake)

    def held(self, path):
        handle = open(path, "a+")
        self.addCleanup(handle.close)
        hs.fcntl.flock(handle, hs.fcntl.LOCK_EX)
        return handle

    def holder_files(self, name="h1", body=None):
        directory = self.state / "holders"
        directory.mkdir(parents=True, exist_ok=True)
        record = directory / f"{name}.json"
        record.write_text(json.dumps({"id": name, "pid": 1, "kind": "kill", "label": "t", "lane": "",
                                      "cores": 1, "gb": 1, "admitted_at": 1.0}) if body is None else body)
        return record, record.with_suffix(".lock")

    def test_tc1_an_unopenable_ticket_ahead_is_kept_and_never_waited_on(self):
        dead = self.state / "tickets" / f"{1:020d}-1-normal.ticket"
        dead.touch()
        with self.deny_open(lambda path, _flags: path == dead):
            self.admit()  # its sleep fails the test: admission within one poll
        self.assertTrue(dead.exists())

    def test_tc1_hard_case_our_own_unknown_ticket_waits_one_poll_then_admits(self):
        ns, seen, slept = int(20_000.0 * 1e9), {}, []
        other = self.state / "tickets" / f"{ns + 1000:020d}-1-normal.ticket"
        other.touch()
        self.held(other)
        own = self.state / "tickets" / f"{ns:020d}-{os.getpid()}-normal.ticket"

        def sleep(_seconds):
            slept.append(_seconds)
            seen["own_kept"] = own.exists()
            if len(slept) > 1:
                self.fail("admission waited more than one poll")

        def denied(path, flags):  # only the probe's read-only open, only before the first sleep
            return path == own and not flags & os.O_CREAT and not slept

        with self.deny_open(denied), \
                mock.patch.object(hs, "decide", return_value=(True, "test")), \
                contextlib.redirect_stderr(io.StringIO()):
            _holder, handle = hs._admit("kill", "t", self.state, CONFIG, read=lambda: IDLE,
                                        sleep=sleep, clock=lambda: 20_000.0)
        handle.close()
        self.assertEqual(len(slept), 1)
        self.assertTrue(seen["own_kept"])
        self.assertTrue(other.exists())

    def test_tc2_a_missing_path_is_dead_and_is_not_created(self):
        missing = self.state / "tickets" / "missing.ticket"
        self.assertEqual(hs._probe(missing), "dead")
        self.assertFalse(missing.exists())

    def test_tc3_a_live_holder_whose_record_cannot_be_read_is_kept(self):
        record, lock = self.holder_files()
        self.held(lock)
        real_read_text = Path.read_text

        def read_text(path, *args, **kwargs):
            if path == record:
                raise OSError(24, "injected EMFILE", str(path))
            return real_read_text(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", read_text):
            self.assertEqual(hs.live_holders(self.state), [])
        self.assertTrue(record.exists())
        self.assertTrue(lock.exists())

    def test_tc4_a_malformed_record_is_kept_while_held_and_removed_once_dead(self):
        record, lock = self.holder_files(body="[]")
        handle = self.held(lock)
        self.assertEqual(hs.live_holders(self.state), [])
        self.assertTrue(record.exists())
        self.assertTrue(lock.exists())
        handle.close()
        self.assertEqual(hs.live_holders(self.state), [])
        self.assertFalse(record.exists())
        self.assertFalse(lock.exists())

    def test_tc5_a_dead_ticket_and_a_dead_holder_are_removed(self):
        dead = self.state / "tickets" / f"{1:020d}-1-normal.ticket"
        dead.touch()
        self.assertEqual(hs._tickets(self.state), [])
        self.assertFalse(dead.exists())
        record, lock = self.holder_files()
        lock.touch()
        self.assertEqual(hs.live_holders(self.state), [])
        self.assertFalse(record.exists())
        self.assertFalse(lock.exists())

    def test_tc7_a_holder_whose_lock_cannot_be_opened_is_kept_and_not_counted(self):
        record, lock = self.holder_files()
        lock.touch()
        with self.deny_open(lambda path, _flags: path == lock):
            self.assertEqual(hs.live_holders(self.state), [])
        self.assertTrue(record.exists())
        self.assertTrue(lock.exists())

    def test_tc8_a_fifo_ticket_or_holder_lock_is_probed_promptly(self):
        ticket = self.state / "tickets" / f"{1:020d}-1-normal.ticket"
        ticket.parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(ticket)
        record, lock = self.holder_files()
        os.mkfifo(lock)
        for scan, fifo in ((hs._tickets, ticket), (hs.live_holders, lock)):
            outcome = {}

            def run(scan=scan, outcome=outcome):
                try:
                    outcome["result"] = scan(self.state)
                except BaseException as exc:  # recorded, asserted below
                    outcome["error"] = exc

            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            thread.join(timeout=5)
            hung = thread.is_alive()
            if hung:  # a blocked read-only open returns once a writer opens the FIFO
                with contextlib.suppress(OSError):
                    os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
                thread.join(timeout=5)
            self.assertFalse(hung, f"{scan.__name__} hung on a FIFO")
            # A FIFO has no holder: the probe reads it as dead, so the scan
            # returns nothing and removes it (and, for a holder, its record).
            self.assertNotIn("error", outcome, f"{scan.__name__} raised on a FIFO")
            self.assertEqual(outcome.get("result"), [], scan.__name__)
            self.assertFalse(fifo.exists(), f"{scan.__name__} kept a dead FIFO")
        self.assertFalse(record.exists(), "live_holders kept a dead FIFO holder's record")

    def test_tc9_the_shared_probe_reads_a_held_lock_as_live_where_exclusive_is_refused(self):
        held, free = self.state / "held.lock", self.state / "free.lock"
        free.touch()
        self.held(held)
        real_flock = hs.fcntl.flock

        def flock(fd, operation):  # NFS: an exclusive flock on a read-only descriptor is EBADF
            if operation & hs.fcntl.LOCK_EX:
                raise OSError(9, "injected EBADF")
            return real_flock(fd, operation)

        with mock.patch.object(hs.fcntl, "flock", flock):
            self.assertEqual(hs._probe(held), "live")
            self.assertEqual(hs._probe(free), "dead")


if __name__ == "__main__":
    unittest.main()
