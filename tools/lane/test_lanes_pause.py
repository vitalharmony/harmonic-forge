"""harmonic-forge#2136: Pause and Resume, against a fake systemd and tmux.

Nothing here freezes a real scope: `lanes_pause.run` is replaced for every
test, and HOME is a temporary folder.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lanes_pause  # noqa: E402

DESKTOP = Path(__file__).resolve().parent / "desktop"


def scope(n: int) -> str:
    return f"tmux-spawn-0000000{n}-aaaa-bbbb-cccc-000000000000.scope"


class Killed(Exception):
    """Stands in for the script being killed at a chosen call."""


class Machine:
    """A fake user manager and tmux server."""

    def __init__(self) -> None:
        self.panes: list[tuple[str, int, str]] = []
        self.cgroups: dict[str, str] = {"self": "0::/user.slice/app.slice/app-lanes.scope\n"}
        self.freezer: dict[str, str] = {}
        self.active: dict[str, str] = {}
        self.stuck: set[str] = set()
        self.calls: list[list[str]] = []
        self.on_call = None
        self.dialog_code = 0
        self.tmux_error = ""

    def lane(self, session: str, n: int, pane: int = 0) -> str:
        name = scope(n)
        self.panes.append((session, pane, str(n)))
        self.cgroups[str(n)] = f"0::/user.slice/app.slice/{name}\n"
        self.freezer[name] = "running"
        self.active[name] = "active"
        return name

    def close(self, name: str) -> None:
        """systemd still answers "running" for a scope that is gone."""
        self.freezer[name] = "running"
        self.active[name] = "inactive"
        self.panes = [pane for pane in self.panes if scope(int(pane[2])) != name]

    def cgroup(self, pid: str) -> str:
        if pid not in self.cgroups:
            raise FileNotFoundError(pid)
        return self.cgroups[pid]

    def run(self, argv, timeout=None):
        self.calls.append(argv)
        if self.on_call:
            self.on_call(argv)
        if argv[0] == "tmux":
            if self.tmux_error:
                return 1, "", self.tmux_error
            return 0, "".join(f"{s} {i} {p}\n" for s, i, p in self.panes), ""
        if argv[0] == "kdialog":
            return self.dialog_code, "", "no display" if self.dialog_code else ""
        verb = argv[2]
        if verb in ("freeze", "thaw"):
            gone = 0
            for name in argv[3:]:
                if self.active.get(name) != "active":
                    gone = 1
                elif name not in self.stuck:
                    self.freezer[name] = "frozen" if verb == "freeze" else "running"
            return gone, "", ""
        if verb == "show":
            names = [word for word in argv[5:]]
            return 0, "\n".join(
                f"Id={name}\nActiveState={self.active.get(name, 'inactive')}\n"
                f"FreezerState={self.freezer.get(name, 'running')}\n" for name in names), ""
        if verb == "list-units":
            live = [name for name, state in self.active.items() if state == "active"]
            return 0, "".join(f"{name} loaded active running tmux child\n" for name in live), ""
        raise AssertionError(argv)

    def frozen(self) -> set[str]:
        return {name for name, state in self.freezer.items() if state == "frozen"}


class PauseCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.machine = Machine()
        for patch in (mock.patch.dict(os.environ, {"HOME": tmp.name}),
                      mock.patch.object(lanes_pause, "run", self.machine.run),
                      mock.patch.object(lanes_pause, "read_cgroup", self.machine.cgroup),
                      mock.patch.object(lanes_pause.ntfy, "notify")):
            started = patch.start()
            self.addCleanup(patch.stop)
        self.notify = started

    def press(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = lanes_pause.main(list(args))
        return code, out.getvalue()

    def record(self) -> dict:
        return json.loads(lanes_pause.record_path().read_text())

    # AC 1 -----------------------------------------------------------------
    def test_every_lane_window_is_paused(self):
        names = {self.machine.lane(session, n) for n, session in enumerate(
            ("lanes", "lanes-advisor", "lanes-lane1b", "alpha", "alpha-advisor", "beta"), 1)}
        code, out = self.press("pause", "--session", "lanes", "--session", "alpha", "--session", "beta")
        self.assertEqual((code, self.machine.frozen()), (0, names))
        self.assertIn("6 lanes paused since", out)

    def test_a_window_that_was_not_named_is_reported_as_left_running(self):
        lane = self.machine.lane("lanes", 1)
        self.machine.lane("alpha", 2)
        code, out = self.press("pause")
        self.assertEqual((code, self.machine.frozen()), (0, {lane}))
        self.assertIn("Left running, not a lane: tmux session alpha", out)

    def test_only_scopes_that_hold_a_lane_are_paused(self):
        lane = self.machine.lane("lanes", 1)
        empty = scope(7)
        self.machine.freezer[empty], self.machine.active[empty] = "running", "active"
        self.machine.lane("scratch", 8)
        code, out = self.press("pause")
        self.assertEqual((code, self.machine.frozen()), (0, {lane}))
        self.assertIn("Left running, not a lane: tmux session scratch", out)

    def test_a_lane_outside_a_tmux_scope_is_reported_and_never_frozen(self):
        self.machine.lane("lanes", 1)
        self.machine.panes.append(("lanes", 1, "50"))
        self.machine.cgroups["50"] = "0::/user.slice/app.slice/app-konsole.scope\n"
        code, out = self.press("pause")
        self.assertEqual(code, 1)
        self.assertIn("NOT paused, still running: lanes pane 2", out)
        self.assertFalse([c for c in self.machine.calls if "app-konsole.scope" in c])

    def test_no_lane_running_is_a_clean_result(self):
        self.machine.tmux_error = "no server running on /run/tmux/1000/default"
        self.assertEqual(self.press("pause"), (0, "Lanes are not paused.\n"))

    def test_a_tmux_that_does_not_answer_is_not_a_clean_pause(self):
        self.machine.tmux_error = "TimeoutExpired"
        code, out = self.press("pause")
        self.assertEqual(code, 1)
        self.assertIn("tmux did not list the lanes", out)

    # AC 2 -----------------------------------------------------------------
    def test_a_partial_pause_names_the_lane_still_running(self):
        self.machine.lane("lanes", 1)
        self.machine.stuck.add(self.machine.lane("lanes", 2, pane=1))
        code, out = self.press("pause")
        self.assertEqual(code, 1)
        self.assertIn("1 lane paused since", out)
        self.assertIn("NOT paused, still running: lanes pane 2", out)

    def test_a_lane_that_closes_during_the_pause_is_not_a_failure(self):
        self.machine.lane("lanes", 1)
        gone = self.machine.lane("lanes", 2, pane=1)
        self.machine.on_call = lambda argv: "freeze" in argv and self.machine.close(gone)
        code, out = self.press("pause")
        self.assertEqual(code, 0)
        self.assertIn("Closed, nothing to pause: lanes pane 2", out)

    def test_systemd_not_answering_is_never_read_as_paused(self):
        self.machine.lane("lanes", 1)
        real = self.machine.run
        silent = lambda argv, timeout=None: (124, "", "") if "show" in argv else real(argv)  # noqa: E731
        with mock.patch.object(lanes_pause, "run", silent):
            code, out = self.press("pause")
        self.assertEqual(code, 1)
        self.assertIn("NOT paused", out)

    # AC 3 -----------------------------------------------------------------
    def test_resume_thaws_only_what_pause_froze(self):
        lane = self.machine.lane("lanes", 1)
        self.press("pause")
        other = self.machine.lane("lanes", 2, pane=1)
        self.machine.freezer[other] = "frozen"
        code, out = self.press("resume")
        self.assertEqual((code, self.machine.frozen()), (0, {other}))
        self.assertIn("Lanes are not paused.", out)
        self.assertEqual(self.record(), {})
        self.assertIn(["systemctl", "--user", "thaw", lane], self.machine.calls)

    def test_a_pause_killed_midway_can_be_resumed(self):
        lane = self.machine.lane("lanes", 1)
        done = []

        def die_once_frozen(argv):
            if done:
                raise Killed
            if "freeze" in argv:
                done.append(1)

        self.machine.on_call = die_once_frozen
        with self.assertRaises(Killed):
            self.press("pause")
        self.machine.on_call = None
        self.assertEqual(self.machine.frozen(), {lane})
        self.assertIn(lane, self.record())
        self.assertEqual(self.press("resume")[0], 0)
        self.assertEqual(self.machine.frozen(), set())

    def test_the_record_is_on_disk_before_the_freeze(self):
        lane = self.machine.lane("lanes", 1)
        seen = []
        self.machine.on_call = lambda argv: "freeze" in argv and seen.append(set(self.record()))
        self.press("pause")
        self.assertEqual(seen, [{lane}])

    def test_a_second_pause_keeps_the_first_ones_record(self):
        first = self.machine.lane("lanes", 1)
        with mock.patch.object(lanes_pause.time, "time", return_value=1000.0):
            self.press("pause")
        self.machine.panes.clear()  # the frozen lane's window is no longer listed
        second = self.machine.lane("alpha", 2)
        with mock.patch.object(lanes_pause.time, "time", return_value=2000.0):
            code, out = self.press("pause", "--session", "alpha")
        self.assertEqual(code, 0)
        self.assertEqual({k: v["since"] for k, v in self.record().items()}, {first: 1000.0, second: 2000.0})
        self.assertIn("2 lanes paused since " + lanes_pause.clock(1000.0), out)
        self.press("resume")
        self.assertEqual(self.machine.frozen(), set())

    def test_a_lane_that_ran_again_starts_a_new_pause_time(self):
        lane = self.machine.lane("lanes", 1)
        with mock.patch.object(lanes_pause.time, "time", return_value=1000.0):
            self.press("pause")
        self.machine.freezer[lane] = "running"
        with mock.patch.object(lanes_pause.time, "time", return_value=2000.0):
            self.press("pause")
        self.assertEqual(self.record()[lane]["since"], 2000.0)

    def test_a_pause_pressed_during_a_resume_waits_for_it(self):
        lane = self.machine.lane("lanes", 1)
        self.press("pause")
        thawing, let_go = threading.Event(), threading.Event()

        def hold(argv):
            if "thaw" in argv:
                thawing.set()
                let_go.wait(5)

        self.machine.on_call = hold
        resume = threading.Thread(target=lanes_pause.main, args=(["resume"],))
        pause = threading.Thread(target=lanes_pause.main, args=(["pause"],))
        with contextlib.redirect_stdout(io.StringIO()):
            resume.start()
            self.assertTrue(thawing.wait(5))
            before = len(self.machine.calls)
            pause.start()
            pause.join(0.3)
            waited = pause.is_alive() and len(self.machine.calls) == before
            let_go.set()
            resume.join(5)
            pause.join(5)
        self.assertTrue(waited, "Pause ran while Resume was still thawing")
        self.assertEqual(self.machine.frozen(), {lane})
        self.assertIn(lane, self.record())

    def test_a_scope_that_will_not_thaw_stays_recorded(self):
        stuck = self.machine.lane("lanes", 1)
        self.machine.lane("lanes", 2, pane=1)
        self.press("pause")
        self.machine.stuck.add(stuck)
        code, out = self.press("resume")
        self.assertEqual((code, set(self.record())), (1, {stuck}))
        self.assertIn("STILL paused: lanes pane 1", out)
        self.machine.stuck.clear()
        self.assertEqual(self.press("resume")[0], 0)
        self.assertEqual(self.machine.frozen(), set())

    def test_a_lane_closed_while_paused_counts_as_done(self):
        lane = self.machine.lane("lanes", 1)
        self.press("pause")
        self.machine.close(lane)
        code, out = self.press("resume")
        self.assertEqual((code, self.record()), (0, {}))
        self.assertIn("Closed: lanes pane 1", out)

    def test_resume_without_a_usable_record_thaws_every_paused_scope(self):
        damaged = ("{not json", "[]", '{"x": 1}', json.dumps({scope(1): {"lane": "lanes", "since": "soon"}}))
        for text in (None, *damaged):
            with self.subTest(record=text):
                self.machine.__init__()
                lane = self.machine.lane("lanes", 1)
                self.press("pause")
                if text is None:
                    lanes_pause.record_path().unlink()
                else:
                    lanes_pause.record_path().write_text(text)
                code, out = self.press("resume")
                self.assertEqual((code, self.machine.frozen()), (0, set()), lane)
                self.assertIn("missing" if text is None else "damaged", out)

    def test_pause_after_a_lost_record_adds_what_is_already_paused(self):
        old = self.machine.lane("lanes", 1)
        self.press("pause")
        lanes_pause.record_path().unlink()
        self.machine.panes.clear()
        new = self.machine.lane("alpha", 2)
        self.press("pause", "--session", "alpha")
        self.assertEqual(set(self.record()), {old, new})

    def test_a_second_resume_is_harmless(self):
        self.machine.lane("lanes", 1)
        self.press("pause")
        self.press("resume")
        self.assertEqual(self.press("resume"), (0, "Lanes are not paused.\n"))

    def test_resume_never_needs_tmux(self):
        self.machine.lane("lanes", 1)
        self.press("pause")
        self.machine.calls.clear()
        self.press("resume")
        self.assertFalse([c for c in self.machine.calls if c[0] == "tmux"])

    # AC 4 -----------------------------------------------------------------
    def test_pause_from_inside_a_lane_is_refused(self):
        self.machine.lane("lanes", 1)
        self.machine.lane("lanes", 2, pane=1)
        self.machine.cgroups["self"] = self.machine.cgroups["1"]
        code, out = self.press("pause")
        self.assertEqual((code, self.machine.frozen()), (2, set()))
        self.assertIn("Refused", out)
        self.assertFalse(lanes_pause.record_path().exists())

    # AC 5 -----------------------------------------------------------------
    def test_status_says_whether_and_since_when(self):
        self.machine.lane("lanes", 1)
        self.assertEqual(self.press("status"), (0, "Lanes are not paused.\n"))
        with mock.patch.object(lanes_pause.time, "time", return_value=1000.0):
            self.press("pause")
        self.assertIn("1 lane paused since " + lanes_pause.clock(1000.0), self.press("status")[1])
        lanes_pause.record_path().write_text("{")
        self.assertIn("1 tmux scope paused, start time unknown.", self.press("status")[1])

    def test_the_phone_notice_carries_the_state_and_names_no_lane(self):
        self.machine.lane("alpha", 1)
        with mock.patch.object(lanes_pause.time, "time", return_value=1000.0):
            self.press("pause", "--desktop", "--session", "alpha")
        text, topic = self.notify.call_args.args
        self.assertEqual(text, f"1 lane paused since {lanes_pause.clock(1000.0)}.")
        self.assertEqual(topic, str(self.home / lanes_pause.ntfy.REMINDER_TOPIC_RELPATH))
        self.assertEqual(self.notify.call_args.kwargs["title"], "Lanes")
        self.assertIn("--passivepopup", self.machine.calls[-1])
        self.press("resume", "--desktop")
        self.assertEqual(self.notify.call_args.args[0], "Lanes are not paused.")

    def test_a_failed_pause_opens_an_error_box(self):
        self.machine.stuck.add(self.machine.lane("lanes", 1))
        self.assertEqual(self.press("pause", "--desktop")[0], 1)
        self.assertIn("--error", self.machine.calls[-1])
        self.assertIn("Pause did not finish", self.notify.call_args.args[0])

    def test_a_failed_notice_or_dialog_changes_nothing(self):
        lane = self.machine.lane("lanes", 1)
        self.notify.side_effect = RuntimeError("no network")
        self.machine.dialog_code = 1
        self.assertEqual(self.press("pause", "--desktop")[0], 0)
        self.assertEqual(self.machine.frozen(), {lane})
        self.assertEqual(self.press("resume", "--desktop")[0], 0)
        self.assertEqual(self.machine.frozen(), set())

    def test_no_notice_without_the_desktop_flag(self):
        self.machine.lane("lanes", 1)
        self.press("pause")
        self.notify.assert_not_called()

    # The buttons ------------------------------------------------------------
    def test_each_button_runs_its_own_verb(self):
        for verb in ("pause", "resume"):
            lines = (DESKTOP / f"lanes-{verb}.desktop").read_text().splitlines()
            command = shlex.split(next(line for line in lines if line.startswith("Exec="))[5:])
            self.assertEqual(command, ["bash", "-lc",
                             f"python3 ~/harmonic-forge/tools/lane/lanes_pause.py {verb} --desktop"])


if __name__ == "__main__":
    unittest.main()
