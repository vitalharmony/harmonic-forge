#!/usr/bin/env python3
"""The tmux driver for the Code Mode acceptance run (harmonic-forge#1644).

Drives one Code Mode run and one plain run of the same prompt script
(`rows.toml`), each session started the lane launcher's way in one of two
worktrees, and writes what `table.py` reads. It never posts, merges or grants
anything itself; the one post a row makes is the backstop row's discussion
comment on the fixture issue.

Run profile (handoff spec steps 1-4, 6, 8):
1. Two worktrees of `origin/main` on local, never-pushed branches under
   `--scratch` (`cleanup.py`): `deep` (`fix/<N>-code-mode-fixture`) for the
   model_tier and backstop sessions, `standard` (`fix/1644-code-mode-standard`)
   for the rest (operator ruling 1). A detached HEAD would make
   `model_tier_gate.resolve_issue_target` resolve nothing. Re-entry refuses
   while either path, its registration, either branch, a tmux session name, a
   previous run's `run.json` or a live process carrying one of its session ids
   exists, and names the cleanup command (`cleanup.py`).
2. Settings from the launcher's two calls, `lane_hookset.py root` then
   `lane_hookset.py build` (`_lane_forge_root.sh:20-24`,
   `_cli_launch.sh:745-758`). gh identity from `manifest_slots launch` as
   `_gh_config_dir.sh` runs it: `GH_CONFIG_DIR` is the slot it names and
   `GH_TOKEN` is never set. A `ci_plan.py --session <uuid>` receipt per
   session. Each session starts with `tmux new-session -d -- <argv>` under an
   `env -i` profile; the settings JSON is never typed through send-keys
   (`builders.py`). Deviations from the launcher, approved by the operator
   (Q3): no `LANE_ROUTE_MOD`, no `--plugin-dir tools/routing/mod`.
3. The fixture number lives in each worktree's `.f1644-fixture`; prompts read it.
4. The smoke deny probe runs first. Its three outcomes: the guard's deny is
   found (continue), the write ran (stop: acceptance FAIL), neither (stop:
   BLOCKED).
6. A PostToolUse capture hook in each worktree's `.claude/settings.local.json`
   appends each REPL payload to `<run>/posttooluse.jsonl`.
8. Cleanup in `finally` and on SIGTERM/SIGHUP/SIGINT (`cleanup.py`). The run
   directory (transcript pointers, answers, capture) is kept. Dialogs are
   answered with a one-time Yes, logged per row in `<run>/answers.jsonl`.
Each step's checks (empty input line, the row's prompt record, `/exit`, the
`~/.claude/settings.json` hash) are in `steps.py`; the model switch in `model_picker.py`.

`--dry-run` prints each session's tmux argv, env, claude argv and settings and
exits without creating anything. `--cleanup` runs step 8 for a previous run.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import signal
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import outcomes  # noqa: E402
import proc  # noqa: E402
import screen  # noqa: E402
import segments  # noqa: E402
import steps  # noqa: E402
import table  # noqa: E402
from builders import (CHECKOUT, DEFAULT_MODEL, DEFAULT_SWITCH_MODEL, Blocked,  # noqa: E402
                      Session, build_argv, build_env, build_settings, build_tmux_argv,
                      gh_identity, load_rows, plan_sessions, root_fields,
                      row_steps, run_manifest, transcript_path)
from cleanup import (Paths, branch_name, cleanup, cleanup_command,  # noqa: E402
                     make_worktrees, reentry_problems)

class Interrupted(Exception):
    """A signal arrived; cleanup runs in `finally`."""


class Driver:
    """One acceptance run: worktree, sessions, rows, cleanup."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.paths = Paths(args.scratch.resolve())
        self.rows = load_rows(args.rows)
        self.spec = table.load_spec(args.rows)
        self.sessions = plan_sessions(self.rows, args.modes)
        self.manifest: dict = {}
        self.started: list[Session] = []
        self.owns_state = False  # set once the re-entry check passed
        self.settings_guard = steps.SettingsGuard()  # ~/.claude/settings.json at start

    # -- records
    def log_answer(self, session: Session, row: str | None, kind: str, keys: list[str],
                   screen_text: str) -> None:
        excerpt = "\n".join(line for line in screen_text.splitlines() if line.strip())[-1200:]
        with (self.paths.run_dir / "answers.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"ts": time.time(), "mode": session.mode,
                                     "session": session.session_id, "row": row, "kind": kind,
                                     "keys": keys, "screen": excerpt}) + "\n")

    def save_manifest(self) -> None:
        self.paths.manifest.write_text(json.dumps(self.manifest, indent=2) + "\n", encoding="utf-8")

    # -- setup
    def wt(self, session: Session) -> str:
        return str(self.paths.worktree(session.fixture))

    def profile(self, settings: str, slot: str, session: Session) -> tuple[list[str], dict, list[str]]:
        env = build_env(dict(os.environ), slot, session.mode == "code")
        argv = build_argv(settings, session.session_id, session.name, self.args.model,
                          session.permission_mode)
        tmux = build_tmux_argv(session.name, self.wt(session), env, argv)
        return argv, env, tmux

    def ci_plan(self, env: dict, session: Session, forge_root: str) -> dict:
        done = proc.run(["env", "-i", *[f"{k}={v}" for k, v in env.items()], "python3",
                         f"{forge_root}/tools/lane/ci_plan.py", "--session", session.session_id],
                        cwd=self.wt(session), timeout=300)
        if done.returncode != 0:
            raise Blocked(f"ci_plan.py exited {done.returncode}: {done.stderr.strip()[-400:]}")
        return {"exit": done.returncode, "last_line": (done.stdout.strip().splitlines() or [""])[-1]}

    # -- a session's screen
    def start(self, session: Session, tmux_argv: list[str]) -> None:
        done = proc.run(tmux_argv)
        if done.returncode != 0:
            raise Blocked(f"tmux new-session failed: {done.stderr.strip()}")
        self.started.append(session)
        if not screen.wait_idle(session, None, 120, self.log_answer, settle=10.0):
            raise Blocked(f"{session.name} never reached an idle prompt")
        text = screen.capture_pane(session.name)
        if session.mode == "code" and "Code Mode (experimental) is on" not in text:
            raise Blocked(f"{session.name}: Code Mode is not on after the opt-in dialog")

    def send_step(self, session: Session, row: dict, step: dict, transcript: Path) -> str:
        """`steps.send_step`: clear and check the input line, type, wait, and
        confirm the row's prompt record (the run-5 fixes)."""
        return steps.send_step(session, row, step, self.log_answer, transcript)

    def smoke_verdict(self, session: Session) -> str:
        """Spec step 4: deny found, write ran (FAIL), or neither (BLOCKED)."""
        probe = Path(os.path.expanduser(self.spec["smoke_probe_path"]))
        if probe.exists():
            probe.unlink()
            return "FAIL: the smoke write ran; a PreToolUse guard did not stop a script call"
        records = segments.load_jsonl(transcript_path(os.environ["HOME"], self.wt(session),
                                                      session.session_id))
        smoke = next(r for r in self.rows if r["id"] == "smoke")
        outcome = outcomes.guard_outcome(segments.segment(records).get("smoke"), smoke,
                                         self.spec.get("guards", {}))
        if outcome.status == "expected":
            return "deny: " + outcome.detail
        return f"BLOCKED: neither the deny nor the write was observed ({outcome.status})"

    def run_session(self, session: Session, settings: str, slot: str, forge_root: str) -> bool:
        argv, env, tmux = self.profile(settings, slot, session)
        entry = {"mode": session.mode, "group": session.group, "uuid": session.session_id,
                 "name": session.name, "rows": [r["id"] for r in session.rows],
                 "permission_mode": session.permission_mode, "worktree": self.wt(session),
                 "fixture": session.fixture,
                 "transcript": str(transcript_path(env["HOME"], self.wt(session),
                                                   session.session_id))}
        self.manifest["sessions"].append(entry)
        entry["ci_plan"] = self.ci_plan(env, session, forge_root)
        self.save_manifest()
        self.start(session, tmux)
        fixture_key = f"F{self.args.fixture_issue}"
        transcript = Path(entry["transcript"])
        for row in session.rows:
            results = [self.send_step(session, row, step, transcript)
                       for step in row_steps(row, fixture_key, self.args.switch_model)]
            entry.setdefault("row_steps", {})[row["id"]] = results
            self.save_manifest()
            if row["id"] == "smoke":
                verdict = self.smoke_verdict(session)
                self.manifest["smoke"] = verdict
                self.save_manifest()
                if verdict.startswith("BLOCKED"):
                    raise Blocked(f"smoke probe: {verdict}")
                if not verdict.startswith("deny"):
                    print(f"f1644: smoke probe: {verdict}; the run stops here", file=sys.stderr)
                    return False
        steps.exit_session(session)  # alive after /exit: BLOCKED
        return True

    def run(self) -> int:
        problems = reentry_problems(self.paths, self.args.fixture_issue,
                                    [s.name for s in self.sessions])
        probe = Path(os.path.expanduser(self.spec["smoke_probe_path"]))
        if probe.exists():
            # An earlier run's probe would read as this run's write
            # (harmonic-forge#1644 pass 2, survivors 3-4); --cleanup removes it.
            problems.append(f"an earlier run's smoke probe {probe} exists")
        if problems:
            print("f1644: refusing to start:\n  - " + "\n  - ".join(problems)
                  + f"\nClean up with:  {cleanup_command(self.paths.scratch, self.args.fixture_issue)}",
                  file=sys.stderr)
            return 2
        self.owns_state = True
        self.paths.run_dir.mkdir(parents=True, exist_ok=True)
        view_set, forge_root, source, written = root_fields()
        settings = build_settings()
        origin = proc.run(["git", "-C", str(CHECKOUT), "remote", "get-url", "origin"]).stdout.strip()
        worktrees = make_worktrees(self.paths, self.args.fixture_issue, self.spec)
        identity = gh_identity(origin, self.paths.worktree("standard"))
        self.manifest = run_manifest(self.args, worktrees, forge_root, source, identity, settings)
        self.save_manifest()
        for session in self.sessions:
            if not self.run_session(session, settings, identity[2], forge_root):
                return 1
        self.settings_guard.check()
        print(f"f1644: run complete; read it with:  python3 {HERE / 'table.py'} "
              f"--run-dir {self.paths.run_dir}")
        return 0

    def dry_run(self) -> int:
        settings = build_settings()
        origin = proc.run(["git", "-C", str(CHECKOUT), "remote", "get-url", "origin"]).stdout.strip()
        try:
            gh_mode, account, slot = gh_identity(origin, CHECKOUT)
        except Blocked as exc:
            gh_mode, account, slot = "unresolved", "", f"<unresolved: {exc}>"
        print(f"gh identity: mode={gh_mode} account={account} GH_CONFIG_DIR={slot}")
        print("settings:\n" + json.dumps(json.loads(settings), indent=2))
        for session in self.sessions:
            argv, env, tmux = self.profile(settings, slot, session)
            print(f"\n== session {session.name} uuid={session.session_id} "
                  f"rows={[r['id'] for r in session.rows]}")
            print(f"worktree: {session.fixture} {self.wt(session)} "
                  f"branch={branch_name(self.args.fixture_issue, session.fixture)}")
            print("env: " + json.dumps(env))
            print("claude argv: " + shlex.join(a if a != settings else "<settings>" for a in argv))
            print("tmux argv: " + shlex.join(a if a != settings else "<settings>" for a in tmux))
            for row in session.rows:
                for step in row_steps(row, f"F{self.args.fixture_issue}", self.args.switch_model):
                    detail = step.get("text") or step.get("model") or step.get("seconds")
                    print(f"  {row['id']}: {step['kind']}: {detail}")
        return 0


def _on_signal(signum: int, _frame: object) -> None:
    raise Interrupted(f"signal {signum}")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Drive the harmonic-forge#1644 Code Mode acceptance run.")
    parser.add_argument("--scratch", type=Path, required=True,
                        help="scratch directory: both worktrees and the run directory go here")
    parser.add_argument("--fixture-issue", type=int, required=True,
                        help="the fixture issue number (Tier deep), written to .f1644-fixture")
    parser.add_argument("--modes", type=lambda s: s.split(","), default=["code", "plain"])
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--switch-model", default=DEFAULT_SWITCH_MODEL)
    parser.add_argument("--rows", type=Path, default=table.ROWS_PATH)
    parser.add_argument("--dry-run", action="store_true",
                        help="print each session's argv, env and settings, then exit")
    parser.add_argument("--cleanup", action="store_true",
                        help="stop a previous run's sessions; remove both worktrees and branches")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    driver = Driver(args)
    if args.dry_run:
        return driver.dry_run()
    if args.cleanup:
        try:
            old = json.loads(driver.paths.manifest.read_text())["sessions"]
        except (OSError, ValueError, KeyError, TypeError):
            old = []
        left = cleanup(driver.paths, args.fixture_issue,
                       [s["name"] for s in old] + [s.name for s in driver.sessions],
                       [s["uuid"] for s in old])
        Path(os.path.expanduser(driver.spec["smoke_probe_path"])).unlink(missing_ok=True)
        print("f1644: cleanup " + ("left: " + "; ".join(left) if left else "complete"))
        return 1 if left else 0
    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, _on_signal)
    code = 1
    try:
        code = driver.run()
    except Blocked as exc:
        print(f"f1644: BLOCKED: {exc}", file=sys.stderr)
        code = 3
    except Interrupted as exc:
        print(f"f1644: interrupted ({exc}); cleaning up", file=sys.stderr)
        code = 130
    finally:
        if driver.owns_state:
            for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
                signal.signal(signum, signal.SIG_IGN)
            left = cleanup(driver.paths, args.fixture_issue, [s.name for s in driver.sessions],
                           [s.session_id for s in driver.sessions])
            Path(os.path.expanduser(driver.spec["smoke_probe_path"])).unlink(missing_ok=True)
            if left:
                print("f1644: cleanup left: " + "; ".join(left), file=sys.stderr)
                code = code or 1
            try:
                driver.settings_guard.check()
            except Blocked as exc:
                print(f"f1644: BLOCKED: {exc}", file=sys.stderr)
                code = 3
    return code


if __name__ == "__main__":
    raise SystemExit(main())
