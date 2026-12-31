"""Core modules run with every operator path blocked from import (harmonic-forge#1569).

The shared AC2 harness of #1569's children, created by harmonic-forge#1590 (D4). A child
issue extends it in two places and changes nothing else:

* `MODULES` names a core module that must import with the belt absent.
* `CHECKS` registers (through `@check`) a function that calls the module's functions
  named in the child's AC2 and returns a JSON-serializable result, which must be the
  same with the operator paths blocked and present.

The checks prove AC2's same-values requirement and nothing more. They do not catch a
core-to-operator import that returns later: that is `hardcode_scan.py --check`'s job
(AC1). Where a child moved its belt-reaching path out of core, no such path is left in
core for a check to call.

Every import and every check runs in its own subprocess (a fresh `sys.modules` and a
fresh module-level state), with `HOME` set to a new tempdir
so a patched read can never write the live `~/.claude/state/belt/` caches. A `--child`
started any other way (by hand, with the real HOME) refuses before it runs an import or
a check: `_run` names its tempdir in `CHILD_HOME_ENV`, and the child runs only when
that equals its `HOME` (harmonic-forge#1591 D16).

Both children have the same `sys.path`, tools/lane included, so the blocker is the only
difference between them: a core module that silently falls back when a belt module
cannot be imported returns different values blocked and unblocked (#1591 D17). The
blocker is a `sys.meta_path` finder that raises ImportError for any module whose file
matches a glob from `hardcode_scan.load_operator_globs` (tools/rules/operator_paths.toml).
"""
from __future__ import annotations

import importlib.abc
import importlib.machinery
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "tools" / "rules"))
sys.path.insert(0, str(HERE))
import hardcode_scan

#: Core modules that must import with every operator path blocked.
MODULES: tuple[str, ...] = (
    "_etag_cache",  # harmonic-forge#1590
    "afk_toggle",  # harmonic-forge#1591
    "_carry_forward", "sticky_receipt", "lane1_rebase",  # harmonic-forge#1592
    # harmonic-forge#1593. l1_post and post_lane_discussion still reach tools/telemetry
    # through route_store; they join when harmonic-forge#1567 lands (ruled residual RR1).
    "candidate_store", "l2_post", "run_tests",
)

#: name -> a function run in a child; its result must match blocked and unblocked.
CHECKS: dict[str, Callable[[], object]] = {}

#: `_run` sets this to its temporary HOME; a `--child` without it refuses (D16).
CHILD_HOME_ENV = "CORE_WITHOUT_BELT_CHILD_HOME"


def check(fn: Callable[[], object]) -> Callable[[], object]:
    CHECKS[fn.__name__] = fn
    return fn


class OperatorBlocker(importlib.abc.MetaPathFinder):
    """Raises ImportError for a module whose file is an operator path."""

    def __init__(self, globs: list[str]):
        self.globs = globs

    def find_spec(self, fullname, path=None, target=None):
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        if spec is None or not spec.origin:
            return None
        try:
            rel = Path(spec.origin).resolve().relative_to(ROOT).as_posix()
        except ValueError:
            return None
        if hardcode_scan.is_operator(rel, self.globs):
            raise ImportError(f"operator path blocked: {rel} ({fullname})")
        return None


# --- checks (each child appends below its own issue's heading) -------------------

# harmonic-forge#1590: `_etag_cache.conditional_get` reached `gh_as_raw` in the belt.
# Both shapes run: with a counter (the belt's) and without one (gate_ci.s0_reader's).
def _etag_reads(with_counter: bool) -> dict:
    import _etag_cache

    requests = []

    def fake_run(cmd, **kw):
        argv = cmd[3:]
        path = [a for a in argv if not a.startswith("-") and a not in ("api", "GET")][0]
        inm = argv[argv.index("-H") + 1].split(": ", 1)[1] if "-H" in argv else None
        requests.append([cmd[0], cmd[1], path, inm])
        if path == "user":
            out, rc = 'HTTP/2.0 200 OK\r\n\r\n{"login": "someone"}', 0
        elif inm == 'W/"v1"':
            out, rc = 'HTTP/2.0 304 Not Modified\r\nEtag: "v1"\r\n\r\n', 1
        else:
            out, rc = 'HTTP/2.0 200 OK\r\nEtag: W/"v1"\r\n\r\n{"n": 1}', 0
        return type("P", (), {"returncode": rc, "stdout": out, "stderr": ""})()

    class Counter:  # duck-typed: the belt's CallCounter is not importable here
        def __init__(self):
            self.recorded, self.headers = 0, 0
            self.calls_304 = self.calls_conditional = self.calls_403_secondary = 0

        def record(self, argv):
            self.recorded += 1

        def record_headers(self, account, headers):
            self.headers += 1

    counter = Counter() if with_counter else None
    real, subprocess.run = subprocess.run, fake_run
    try:
        reads = [list(_etag_cache.conditional_get("acct", "repos/o/r/issues/1", counter))
                 for _ in range(2)]
    finally:
        subprocess.run = real
    return {"reads": reads, "requests": requests,
            "counter": vars(counter) if counter else None}


@check
def etag_conditional_get() -> object:
    return _etag_reads(True)


@check
def etag_conditional_get_no_counter() -> object:
    return _etag_reads(False)


# harmonic-forge#1591: afk_toggle imported belt_heartbeat for the idle-cutoff helpers,
# which moved to the belt. Its remaining functions must return the same values.
sys.path.insert(0, str(ROOT / "tools" / "hooks"))


@check
def afk_toggle_state() -> object:
    import afk_toggle

    out = [afk_toggle.is_on(), afk_toggle.last_action_age("1", now=2000.0)]
    out.append(afk_toggle.record_lane_action("1", now=1000.0))
    out.append(afk_toggle.record_lane_action("l2", now=1500.0))
    out += [afk_toggle.last_action_age("1", now=2000.0),
            afk_toggle.last_action_age("2", now=2000.0)]
    out.append(afk_toggle.toggle({"prompt": "/afk on", "session_id": "s", "cwd": "."},
                                 "cli", now=0.0) is not None)
    out += [afk_toggle.is_on(), afk_toggle.last_action_age("1", now=2000.0)]
    return out


# harmonic-forge#1592: these imported watch_lane_posts (now operator) for its comment
# grammar and thread reads; the grammar moved to lane_comment_grammar, the reads to
# issue_thread. Each check calls the path that reached the belt.
HANDOFF = "## Handoff: F7\n\n<!-- l1-post v1; kind=handoff; plan-first=false; posted-by=LANE1 -->\n"


@check
def grammar_classify_handoff() -> object:
    import lane_comment_grammar
    return lane_comment_grammar._classify(HANDOFF)


@check
def sticky_receipt_rework_kind() -> object:
    import sticky_receipt
    return sticky_receipt.rework_kind("## Rework\n\n<!-- l1-post v1; kind=rework; rework=relay -->\n")


@check
def carry_forward_check_unreadable_thread() -> object:
    from unittest import mock
    import _carry_forward
    with mock.patch("issue_thread.comments", return_value=None):
        return _carry_forward.check("o/r", 7, "feat/7-x")


@check
def lane1_rebase_newest_lane_marker() -> object:
    # grants -> _comment_unedited -> _carry_forward.unedited, with the belt blocked.
    import hashlib
    from unittest import mock
    import lane1_rebase
    prefix = f"## Lane 3 Gate Results — PASS\n\n**Verdict:** PASS\nHead-SHA: `{'1' * 40}`"
    digest = hashlib.sha256(prefix.encode()).hexdigest()
    body = f"{prefix}\n\n<!-- l1-post v1; kind=gate-result; posted-by=LANE3; body-sha256={digest}; -->\n"
    at = "2026-11-30T00:00:00Z"
    comment = {"id": 100, "body": body, "created_at": at, "updated_at": at}
    with mock.patch("issue_thread.comments", return_value=[comment]), \
            mock.patch.object(lane1_rebase, "repo_slug", return_value="o/r"):
        return lane1_rebase.newest_lane_marker("/x", 7)


def _issue_get(status: int):
    """A `conditional_get` serving issue o/r#7 (state open, tooling-exception) at
    `status`, and 404 for any other path, so a swapped argument reads as missing.
    Patched below `issue_thread.labels`, so each caller's real label read runs."""
    import _etag_cache
    body = json.dumps({"number": 7, "title": "t", "state": "open", "state_reason": None, "body": "b",
                       "user": {"login": "u"}, "labels": [{"name": "tooling-exception"}], "milestone": None,
                       "comments": 0, "created_at": "t", "updated_at": "t", "closed_at": None,
                       "html_url": "https://github.com/o/r/issues/7"})

    def get(account, path, counter=None):
        if account == "acct" and path == "repos/o/r/issues/7":
            return _etag_cache.Response(status, body, False)
        return _etag_cache.Response(404, None, False)
    return get


@check
def lane1_rebase_issue_labels() -> object:
    # the second lane1_rebase path that reached the belt (_read_issue_meta)
    from unittest import mock
    import issue_thread  # noqa: F401 -- puts tools/onboard (manifest_identity) on the path
    import lane1_rebase
    out = []
    for status in (200, 500):
        with mock.patch("_etag_cache.conditional_get", side_effect=_issue_get(status)), \
                mock.patch("_etag_cache.gh_as_raw", side_effect=OSError("GraphQL is not read here")), \
                mock.patch("manifest_identity.account_for", return_value="acct"), \
                mock.patch.object(lane1_rebase, "repo_slug", return_value="o/r"):
            try:
                out.append(sorted(lane1_rebase.issue_labels("/x", 7)))
            except lane1_rebase.Exit as exc:
                out.append([exc.code, exc.message])
    return out


@check
def carry_forward_validate_reads_labels() -> object:
    # validate()'s own label read (l1_post passes no labels=); every other check stubbed
    from unittest import mock
    import issue_thread  # noqa: F401 -- puts tools/onboard (manifest_identity) on the path
    import _carry_forward
    out = []
    for status in (200, 500):
        with mock.patch("_etag_cache.conditional_get", side_effect=_issue_get(status)), \
                mock.patch("_etag_cache.gh_as_raw", side_effect=OSError("GraphQL is not read here")), \
                mock.patch("manifest_identity.account_for", return_value="acct"), \
                mock.patch.multiple(_carry_forward, check_pass_comment=lambda *a: [],
                                    check_no_newer_gate_report=lambda *a: [],
                                    check_repo=lambda *a: [], fetch=lambda *a: [],
                                    check_head=lambda *a: [], check_patch_identity=lambda *a: [],
                                    check_not_hand_resolved=lambda *a: [],
                                    check_ci=lambda *a: []):
            out.append([str(r) for r in _carry_forward.validate(
                "o/r", 7, 1, "a" * 40, "b" * 40, "feat/7-x", comments=[], excluded=set())])
    return out


# harmonic-forge#1593: the posters and run_tests imported belt_candidates for its writer,
# which moved to the core candidate_store. Each check records through the poster's path.
sys.path.append(str(ROOT / "tools"))  # run_tests


def _recorded(base: Path) -> list:
    return [[p.name, {k: v for k, v in json.loads(p.read_text()).items() if k != "posted_at"}]
            for p in sorted(base.glob("*.json"))]


@check
def candidate_store_record() -> object:
    import candidate_store
    with tempfile.TemporaryDirectory() as tmp:
        candidate_store.record_candidate("o/r", 7, "handoff", "l1", base_dir=Path(tmp))
        return _recorded(Path(tmp))


@check
def l2_post_main_records() -> object:
    import contextlib
    import io
    from unittest import mock
    import candidate_store
    import l2_post as lp
    argv = ["l2_post.py", "post", "--repo", "o/r", "--issue", "9", "--kind", "plan", "--status",
            "s", "--change", "c", "--next", "n", "--receipts", "[]", "--narrative-file", "/dev/null"]
    with tempfile.TemporaryDirectory() as tmp, mock.patch.object(sys, "argv", argv), \
            mock.patch.object(candidate_store, "DEFAULT_CANDIDATES_DIR", Path(tmp)), \
            mock.patch.multiple(lp, apply_project_identity=mock.Mock(), _record_attrib=mock.Mock(),
                                lock_blocks=mock.Mock(return_value=False),
                                load_receipts=mock.Mock(return_value=[]),
                                post=mock.Mock(return_value={"comment_id": 1, "url": "u"})), \
            mock.patch.object(lp.afk_toggle, "record_lane_action"), \
            mock.patch.object(lp.tasklist_owed, "record_post"), \
            contextlib.redirect_stdout(io.StringIO()):
        lp.main()
        return _recorded(Path(tmp))


@check
def run_tests_redirects_the_writer() -> object:
    import candidate_store
    import run_tests
    with tempfile.TemporaryDirectory() as tmp, run_tests.redirected_belt_candidates_dir(Path(tmp)):
        candidate_store.record_candidate("o/r", 8, "plan", "l2")
        return _recorded(Path(tmp))


# --- child entry point and the tests ----------------------------------------------

def _refuse_outside_run() -> str | None:
    """Why this `--child` must not run, or None when `_run` started it (D16)."""
    marker, home = os.environ.get(CHILD_HOME_ENV), os.environ.get("HOME")
    if not marker or marker != home:
        return (f"test_core_without_belt: --child refuses: run it through the tests, "
                f"not by hand ({CHILD_HOME_ENV} must name this HOME, a temporary one)")
    return None


def _child(blocked: bool, kind: str, name: str) -> None:
    # The same path in both runs (D17): the blocker alone decides what is importable.
    sys.path.insert(0, str(ROOT / "tools" / "lane"))
    if blocked:
        sys.meta_path.insert(0, OperatorBlocker(hardcode_scan.load_operator_globs(ROOT)))
    if kind == "import":
        __import__(name)
        print(json.dumps({"imported": name}))
    else:
        print(json.dumps(CHECKS[name]()))


def _run(blocked: bool, kind: str, name: str) -> subprocess.CompletedProcess:
    with tempfile.TemporaryDirectory() as home:
        env = {**os.environ, "HOME": home, CHILD_HOME_ENV: home}
        return subprocess.run(
            [sys.executable, "-B", str(Path(__file__).resolve()), "--child",
             "1" if blocked else "0", kind, name],
            capture_output=True, text=True, env=env, cwd=home, timeout=120)


class CoreWithoutBeltTests(unittest.TestCase):
    def test_the_blocker_blocks_the_belt(self):
        proc = _run(True, "import", "belt_mechanics")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("operator path blocked: tools/gh/belt_mechanics.py", proc.stderr)

    def test_the_unblocked_child_can_import_the_belt_in_tools_lane(self):
        # D17: without tools/lane on the path, a fallback in a core module taken when
        # belt_heartbeat is missing would run in both children and compare equal.
        proc = _run(False, "import", "belt_heartbeat")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("operator path blocked: tools/lane/belt_heartbeat.py",
                      _run(True, "import", "belt_heartbeat").stderr)

    def test_a_child_outside_run_refuses_and_writes_nothing(self):
        # D16: a hand-run `--child` once wrote the operator's real afk state.
        base = {k: v for k, v in os.environ.items() if k != CHILD_HOME_ENV}
        for label, extra in (("missing", {}), ("another dir", {CHILD_HOME_ENV: "/nonexistent"})):
            with self.subTest(marker=label), tempfile.TemporaryDirectory() as home:
                proc = subprocess.run(
                    [sys.executable, "-B", str(Path(__file__).resolve()), "--child",
                     "0", "check", "afk_toggle_state"],
                    capture_output=True, text=True, env={**base, **extra, "HOME": home},
                    cwd=home, timeout=120)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(proc.stdout, "")
                self.assertEqual(len(proc.stderr.strip().splitlines()), 1, proc.stderr)
                self.assertIn("--child refuses", proc.stderr)
                self.assertEqual(list(Path(home).iterdir()), [])

    def test_each_core_module_imports_with_the_belt_blocked(self):
        for name in MODULES:
            with self.subTest(module=name):
                proc = _run(True, "import", name)
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_each_check_runs_the_same_blocked_and_unblocked(self):
        for name in CHECKS:
            with self.subTest(check=name):
                blocked, present = _run(True, "check", name), _run(False, "check", name)
                self.assertEqual(blocked.returncode, 0, blocked.stderr)
                self.assertEqual(present.returncode, 0, present.stderr)
                self.assertEqual(json.loads(blocked.stdout), json.loads(present.stdout))

    def test_f1592_checks_read_what_the_belt_read(self):
        want = {"grammar_classify_handoff": ["l1", "handoff"], "sticky_receipt_rework_kind": "relay",
                "carry_forward_check_unreadable_thread": [3, ["cannot read the comments of o/r#7 (retry)"]],
                "lane1_rebase_newest_lane_marker": f"l3.pass:{'1' * 40}",
                "lane1_rebase_issue_labels": [["tooling-exception"],
                                              [4, "cannot read the labels of #7"]],
                "carry_forward_validate_reads_labels": [
                    ["the issue is tooling-exception: no Lane 3 gate exists to carry forward"],
                    ["cannot read the issue's labels (retry)"]]}
        for name, value in want.items():
            with self.subTest(check=name):
                proc = _run(True, "check", name)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(json.loads(proc.stdout), value)

    def test_f1593_checks_record_what_the_posters_recorded(self):
        def entry(n, kind, by):
            return [[f"o__r__{n}.json", {"repo": "o/r", "issue": n, "kind": kind, "posted_by": by}]]
        want = {"candidate_store_record": entry(7, "handoff", "l1"),
                "l2_post_main_records": entry(9, "plan", "l2"),
                "run_tests_redirects_the_writer": entry(8, "plan", "l2")}
        for name, value in want.items():
            with self.subTest(check=name):
                proc = _run(True, "check", name)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(json.loads(proc.stdout), value)

    def test_etag_conditional_get_serves_the_cached_body_on_a_304(self):
        proc = _run(True, "check", "etag_conditional_get")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["reads"], [[200, '{"n": 1}', False], [304, '{"n": 1}', True]])
        self.assertEqual(result["requests"][-1][3], 'W/"v1"')
        self.assertEqual(result["counter"]["calls_304"], 1)

    def test_etag_conditional_get_without_a_counter_runs_with_the_belt_blocked(self):
        # gate_ci.s0_reader's shape: no counter (the harmonic-forge#1590 round 1 survivor).
        proc = _run(True, "check", "etag_conditional_get_no_counter")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["reads"], [[200, '{"n": 1}', False], [304, '{"n": 1}', True]])
        self.assertIsNone(result["counter"])


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        if (refusal := _refuse_outside_run()) is not None:
            print(refusal, file=sys.stderr)
            raise SystemExit(2)
        _child(sys.argv[2] == "1", sys.argv[3], sys.argv[4])
    else:
        unittest.main()
