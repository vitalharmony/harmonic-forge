"""harmonic-forge#2136: Pause and Resume, against a fake systemd and tmux.

Nothing here freezes a real scope: `lanes_pause.run` is replaced for every
test, and HOME is a temporary folder.
"""
from __future__ import annotations

import contextlib
import fcntl
import fnmatch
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
#: The real one; every test but RealRun replaces it.
REAL_RUN = lanes_pause.run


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
        #: A freeze or thaw that reaches one of these gets no further and never answers.
        self.hung: set[str] = set()
        self.unreadable: set[str] = set()
        self.calls: list[list[str]] = []
        self.on_call = None
        self.dialog_code = 0
        self.tmux_error = ""
        #: systemctl verbs that get no answer.
        self.silent: set[str] = set()
        #: Whether each freeze and thaw was given the lock to hold.
        self.held: list[bool] = []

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
        if pid in self.unreadable:
            raise PermissionError(13, "Permission denied")
        if pid not in self.cgroups:
            raise FileNotFoundError(pid)
        return self.cgroups[pid]

    def run(self, argv, timeout=None, keep=()):
        self.calls.append(argv)
        if self.on_call:
            self.on_call(argv)
        if argv[0] == "tmux":
            if self.tmux_error:
                return 1, "", self.tmux_error
            # Without -a, tmux lists one session.
            return 0, "".join(f"{s} {i} {p}\n" for s, i, p in self.panes
                              if "-a" in argv or s == self.panes[0][0]), ""
        if argv[0] == "kdialog":
            return self.dialog_code, "", "no display" if self.dialog_code else ""
        if argv[:2] != ["systemctl", "--user"]:
            raise AssertionError(argv)
        verb = argv[2]
        if verb in self.silent:
            return 124, "", "TimeoutExpired"
        if verb in ("freeze", "thaw"):
            self.held.append(bool(keep))
            gone = 0
            for name in argv[3:]:
                if name in self.hung:
                    self.freezer[name] = "freezing"
                    return 124, "", "TimeoutExpired"
                if self.active.get(name) != "active":
                    gone = 1
                elif name not in self.stuck:
                    self.freezer[name] = "frozen" if verb == "freeze" else "running"
            return gone, "", ""
        if verb == "show":
            # Only the properties that were asked for.
            asked = argv[argv.index("-p") + 1].split(",")
            blocks = []
            for name in argv[argv.index("-p") + 2:]:
                known = {"Id": name, "ActiveState": self.active.get(name, "inactive"),
                         "FreezerState": self.freezer.get(name, "running")}
                blocks.append("".join(f"{key}={known[key]}\n" for key in asked))
            return 0, "\n".join(blocks), ""
        if verb == "list-units":
            # Only the units the pattern matches.
            live = [name for name, state in self.active.items()
                    if state == "active" and fnmatch.fnmatch(name, argv[-1])]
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
    def test_every_pane_in_every_window_is_paused(self):
        names = {self.machine.lane(session, n) for n, session in enumerate(
            ("lanes", "lanes-advisor", "lanes-lane1b", "alpha", "alpha-advisor", "beta"), 1)}
        code, out = self.press("pause")
        self.assertEqual((code, self.machine.frozen()), (0, names))
        self.assertIn("6 lanes paused since", out)

    def test_an_empty_scope_is_skipped(self):
        lane = self.machine.lane("lanes", 1)
        empty = scope(7)
        self.machine.freezer[empty], self.machine.active[empty] = "running", "active"
        code, _out = self.press("pause")
        self.assertEqual((code, self.machine.frozen()), (0, {lane}))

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
        for error in ("TimeoutExpired", "error connecting to /run/tmux/1000/default (No such file or directory)"):
            with self.subTest(error=error):
                self.machine.tmux_error = error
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

    def test_an_unanswered_question_is_never_read_as_an_answer(self):
        """Every verb, with the record good and lost, and each question unanswered."""
        for verb in ("pause", "resume", "status"):
            for lost in (False, True):
                for question in ("show", "list-units"):
                    if question == "list-units" and not lost:
                        continue  # never asked while the record is good
                    with self.subTest(verb=verb, lost=lost, question=question):
                        self.machine.__init__()
                        lanes = {self.machine.lane("lanes", 1), self.machine.lane("lanes", 2, pane=1)}
                        self.press("pause")
                        if lost:
                            lanes_pause.record_path().unlink()
                        self.machine.silent = {question}
                        code, out = self.press(verb)
                        self.assertEqual(code, 1)
                        self.assertNotIn("Lanes are not paused.", out)
                        self.assertNotRegex(out, r"(?m)\d lanes? paused|^(Paused|Running|Frozen):")
                        self.assertRegex(out, "systemd")
                        # No frozen lane may leave a record that does not name it.
                        record, problem = lanes_pause.load_record()
                        self.assertTrue(problem or self.machine.frozen() <= set(record), record)
                        self.machine.silent = set()
                        self.press("resume")
                        self.assertEqual(self.machine.frozen(), set(), lanes)

    def test_a_freeze_whose_result_is_not_known_says_so(self):
        self.machine.lane("lanes", 1)
        self.press("pause")
        self.press("resume")  # leaves a good, empty record
        self.machine.silent = {"show"}
        code, out = self.press("pause", "--desktop")
        self.assertEqual(code, 1)
        self.assertIn(f"Not known to be paused, {lanes_pause.NO_ANSWER}: lanes pane 1", out)
        self.assertTrue(self.notify.call_args.args[0].startswith("Not known whether 1 lane is paused."))

    def test_a_lane_no_longer_listed_is_reported_when_its_state_is_not_known(self):
        self.machine.lane("lanes", 1)
        self.press("pause")
        self.machine.panes.clear()
        self.machine.silent = {"show"}
        code, out = self.press("pause")
        self.assertEqual(code, 1)
        self.assertIn(f"Not known to be paused, {lanes_pause.NO_ANSWER}: lanes pane 1", out)

    def test_an_unknown_state_drops_the_first_pause_time(self):
        """The lane may have run in between, so its old start time would be a guess."""
        for listed in (True, False):
            with self.subTest(listed=listed):
                self.machine.__init__()
                lanes_pause.record_path().unlink(missing_ok=True)
                lane = self.machine.lane("lanes", 1)
                self.press("pause")
                if not listed:
                    self.machine.panes.clear()
                self.machine.silent = {"show"}
                self.press("pause")
                self.assertIsNone(self.record()[lane]["since"])
                self.machine.silent = set()
                self.assertIn("1 lane paused, start time unknown.", self.press("status")[1])

    def test_a_new_lane_of_unknown_state_has_a_start_time(self):
        lane = self.machine.lane("lanes", 1)
        self.press("pause")
        self.press("resume")  # leaves a good, empty record
        self.machine.silent = {"show"}
        with mock.patch.object(lanes_pause.time, "time", return_value=2000.0):
            self.press("pause")
        self.assertEqual(self.record()[lane]["since"], 2000.0)

    def test_a_lane_that_hangs_the_freeze_stops_no_other(self):
        hung = self.machine.lane("lanes", 1)
        others = {self.machine.lane("lanes", n, pane=n) for n in (2, 3)}
        self.machine.hung = {hung}
        code, out = self.press("pause")
        self.assertEqual((code, self.machine.frozen()), (1, others))
        self.assertIn("2 lanes paused since", out)
        self.assertIn("Not known whether 1 lane is paused.", out)
        self.assertIn(f"Not known to be paused, {lanes_pause.NO_ANSWER}: lanes pane 1", out)

    def test_a_halfway_lane_is_neither_paused_nor_running(self):
        """Every verb, with the record good and lost, for each word systemd uses and for none."""
        for verb in ("pause", "resume", "status"):
            for lost in (False, True):
                for word in ("freezing", "thawing", "", None):
                    with self.subTest(verb=verb, lost=lost, word=word):
                        self.machine.__init__()
                        lane = self.machine.lane("lanes", 1)
                        whole = self.machine.lane("lanes", 2, pane=1)
                        self.press("pause")
                        if lost:
                            lanes_pause.record_path().unlink()
                        self.machine.stuck = {lane}
                        self.machine.freezer[lane] = word
                        code, out = self.press(verb)
                        self.assertEqual(code, 1)
                        self.assertIn("Not known whether 1 lane is paused.", out)
                        self.assertRegex(out, "(?m)^Not known to be .*, " + lanes_pause.NO_ANSWER)
                        self.assertEqual("1 lane paused" in out, verb != "resume")
                        if verb != "status":
                            self.assertIn(lane, self.record())
                        self.assertEqual(whole in self.machine.frozen(), verb != "resume")

    def test_a_pane_that_has_ended_is_no_lane(self):
        lane = self.machine.lane("lanes", 1)
        self.machine.lane("lanes", 2, pane=1)
        for ended in (FileNotFoundError(2, "gone"), ProcessLookupError(3, "gone")):
            with self.subTest(error=type(ended).__name__):
                read = self.machine.cgroup

                def cgroup(pid):
                    if pid == "2":
                        raise ended
                    return read(pid)

                with mock.patch.object(lanes_pause, "read_cgroup", cgroup):
                    code, out = self.press("pause")
                self.assertEqual((code, self.machine.frozen()), (0, {lane}))
                self.assertNotIn("lanes pane 2", out)

    def test_a_pane_that_cannot_be_read_is_not_known(self):
        self.machine.lane("lanes", 1)
        self.machine.unreadable = {"1"}
        code, out = self.press("pause")
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith("Not known whether 1 lane is paused."), out)
        self.assertIn("Not known to be paused, its process could not be read (Permission denied): lanes pane 1", out)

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

    def test_a_pause_killed_between_two_freezes_can_be_resumed(self):
        lanes = {self.machine.lane("lanes", 1), self.machine.lane("lanes", 2, pane=1)}
        calls = []

        def die_at_the_second(argv):
            if "freeze" in argv:
                calls.append(1)
                if len(calls) == 2:
                    raise Killed

        self.machine.on_call = die_at_the_second
        with self.assertRaises(Killed):
            self.press("pause")
        self.machine.on_call = None
        self.assertEqual((len(self.machine.frozen()), set(self.record())), (1, lanes))
        self.assertEqual(self.press("resume")[0], 0)
        self.assertEqual(self.machine.frozen(), set())

    def test_a_full_disk_during_resume_still_says_how_the_lanes_are(self):
        for stuck in (False, True):
            with self.subTest(stuck=stuck):
                self.machine.__init__()
                lane = self.machine.lane("lanes", 1)
                self.machine.lane("lanes", 2, pane=1)
                self.press("pause")
                self.machine.stuck = {lane} if stuck else set()
                with mock.patch.object(lanes_pause.os, "fsync", side_effect=OSError(28, "No space left on device")):
                    code, out = self.press("resume", "--desktop")
                self.assertEqual((code, self.machine.frozen()), ((1, {lane}) if stuck else (0, set())))
                first = "1 lane paused since" if stuck else "Lanes are not paused."
                self.assertTrue(out.startswith(first), out)
                self.assertTrue(self.notify.call_args.args[0].startswith(first))
                self.assertEqual("STILL paused: lanes pane 1" in out, stuck)
                self.assertIn("The record of paused lanes was not updated: No space left on device.", out)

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
            code, out = self.press("pause")
        self.assertEqual(code, 0)
        self.assertEqual({k: v["since"] for k, v in self.record().items()}, {first: 1000.0, second: 2000.0})
        self.assertIn("2 lanes paused since " + lanes_pause.clock(1000.0), out)
        self.press("resume")
        self.assertEqual(self.machine.frozen(), set())

    def test_a_plain_second_press_changes_nothing(self):
        lane = self.machine.lane("lanes", 1)
        with mock.patch.object(lanes_pause.time, "time", return_value=1000.0):
            first = self.press("pause")
        with mock.patch.object(lanes_pause.time, "time", return_value=2000.0):
            self.assertEqual(self.press("pause"), first)
        self.assertEqual((self.machine.frozen(), self.record()[lane]["since"]), ({lane}, 1000.0))

    def test_every_freeze_and_thaw_holds_the_lock(self):
        self.machine.lane("lanes", 1)
        self.machine.lane("lanes", 2, pane=1)
        self.press("pause")
        self.press("resume")
        self.assertEqual(self.machine.held, [True] * 4)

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
        entry = {"lane": "lanes", "since": 1000.0}
        damaged = ["{not json", "[]", '{"x": 1}'] + [json.dumps({scope(1): bad}) for bad in (
            {**entry, "since": "soon"}, {**entry, "since": 1e20}, {**entry, "since": float("nan")}, {"lane": "lanes"})]
        for text in (None, *damaged):
            with self.subTest(record=text):
                self.machine.__init__()
                self.machine.lane("lanes", 1)
                self.machine.lane("lanes", 2, pane=1)
                self.press("pause")
                if text is None:
                    lanes_pause.record_path().unlink()
                else:
                    lanes_pause.record_path().write_text(text)
                self.assertIn("2 lanes paused, start time unknown.", self.press("status")[1])
                code, out = self.press("resume")
                self.assertEqual((code, self.machine.frozen()), (0, set()))
                self.assertIn("missing" if text is None else "damaged", out)

    def test_a_lost_record_and_a_stuck_lane_are_not_reported_as_resumed(self):
        self.machine.stuck.add(self.machine.lane("lanes", 1))
        self.machine.freezer[scope(1)] = "frozen"
        code, out = self.press("resume")
        self.assertEqual(code, 1)
        self.assertIn("STILL paused", out)
        self.assertNotIn("resumed", out)

    def test_pause_after_a_lost_record_adds_what_is_already_paused(self):
        old = self.machine.lane("lanes", 1)
        self.press("pause")
        lanes_pause.record_path().unlink()
        self.machine.panes.clear()
        new = self.machine.lane("alpha", 2)
        _code, out = self.press("pause")
        self.assertEqual(set(self.record()), {old, new})
        self.assertIn("2 lanes paused, start time unknown.", out)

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
    def test_pause_from_inside_any_pane_is_refused(self):
        self.machine.lane("lanes", 1)
        self.machine.lane("alpha", 2)
        for listed in (True, False):
            with self.subTest(listed=listed):
                self.machine.cgroups["self"] = self.machine.cgroups["2"]
                if not listed:
                    self.machine.tmux_error = "TimeoutExpired"
                code, out = self.press("pause")
                self.assertEqual((code, self.machine.frozen()), (2, set()))
                self.assertIn("Refused", out)
                self.assertFalse(lanes_pause.record_path().exists())

    def test_pause_that_cannot_tell_where_it_runs_freezes_nothing(self):
        self.machine.lane("lanes", 1)
        del self.machine.cgroups["self"]
        code, out = self.press("pause")
        self.assertEqual((code, self.machine.frozen()), (1, set()))
        self.assertIn("Pause could not finish", out)

    # AC 5 -----------------------------------------------------------------
    def test_status_says_whether_and_since_when(self):
        self.machine.lane("lanes", 1)
        self.assertEqual(self.press("status"), (0, "Lanes are not paused.\n"))
        with mock.patch.object(lanes_pause.time, "time", return_value=1000.0):
            self.press("pause")
        self.assertIn("1 lane paused since " + lanes_pause.clock(1000.0), self.press("status")[1])
        lanes_pause.record_path().write_text("{")
        self.assertIn("1 lane paused, start time unknown.", self.press("status")[1])

    def test_status_reports_the_live_state_not_the_record(self):
        self.machine.lane("lanes", 1)
        closed = self.machine.lane("lanes", 2, pane=1)
        self.press("pause")
        self.machine.close(closed)
        code, out = self.press("status")
        self.assertEqual(code, 0)
        self.assertIn("1 lane paused since", out)
        self.assertIn("Closed: lanes pane 2", out)

    def test_the_phone_notice_carries_the_state_and_names_no_lane(self):
        self.machine.lane("alpha", 1)
        with mock.patch.object(lanes_pause.time, "time", return_value=1000.0):
            self.press("pause", "--desktop")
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

    def test_a_full_disk_still_shows_the_failure_and_freezes_nothing(self):
        self.machine.lane("lanes", 1)
        with mock.patch.object(lanes_pause.os, "fsync", side_effect=OSError(28, "No space left on device")):
            code, out = self.press("pause", "--desktop")
        self.assertEqual((code, self.machine.frozen()), (1, set()))
        self.assertIn("Pause could not finish: No space left on device.", out)
        self.assertIn("--error", self.machine.calls[-1])
        self.assertIn("Pause did not finish", self.notify.call_args.args[0])
        self.assertEqual([path.suffix for path in lanes_pause.record_path().parent.iterdir()], [".lock"])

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


class RealRun(unittest.TestCase):
    """`run` itself, on harmless commands."""

    def test_a_command_that_answers(self):
        self.assertEqual(REAL_RUN(["sh", "-c", "echo out; echo err >&2; exit 3"]), (3, "out\n", "err\n"))

    def test_a_command_that_hangs_or_is_missing_is_no_answer(self):
        self.assertEqual(REAL_RUN(["sleep", "30"], timeout=0.2), (124, "", "TimeoutExpired"))
        self.assertEqual(REAL_RUN(["no-such-program-2136"]), (124, "", "FileNotFoundError"))

    def test_a_kept_lock_is_held_until_the_command_ends(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lock"
            lock = path.open("a")
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            go = Path(tmp) / "go"
            os.mkfifo(go)
            started = Path(tmp) / "started"
            child = threading.Thread(target=REAL_RUN, args=(
                ["sh", "-c", f"touch {started}; read _ < {go}"],), kwargs={"keep": (lock.fileno(),)})
            child.start()
            while not started.exists():
                child.join(0.01)
            lock.close()  # what the kernel does when the press is killed
            with path.open("a") as other:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                go.write_text("\n")
                child.join(5)
                fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


if __name__ == "__main__":
    unittest.main()
