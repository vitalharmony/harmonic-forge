"""harmonic-forge#1363: the SCAN grant, bounded_scan.py and the shim's admission.

Fake gh runners and temporary stores only: nothing reads the network, the real
grant store, the real snapshot cache or the real receipts file."""
from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "hooks"))
import bounded_scan as bs  # noqa: E402
import scan_grant  # noqa: E402

REPO = "vitalharmony/hrse"
SESSION = "sess-test"


def _load_shim():
    loader = importlib.machinery.SourceFileLoader("gh_shim_under_test", str(HERE / "gh_shim"))
    spec = importlib.util.spec_from_loader("gh_shim_under_test", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def page_output(status: int, items=None, etag='W/"e1"', link="", remaining=None):
    head = f"HTTP/2.0 {status} {'OK' if status == 200 else 'Not Modified'}\nEtag: {etag}\n"
    if remaining is not None:
        head += f"X-Ratelimit-Remaining: {remaining}\n"
    if link:
        head += f"Link: {link}\n"
    body = json.dumps(items) if items is not None else ""
    return head + "\n" + body


def setUpModule() -> None:
    """Who sent the prompt is not under test here. A Claude session's own
    entrypoint would ask for a proof (harmonic-forge#2133)."""
    env = mock.patch.dict(os.environ)
    env.start()
    unittest.addModuleCleanup(env.stop)
    os.environ.pop("CLAUDE_CODE_ENTRYPOINT", None)


class Runner:
    """Answers each page of a list call from `pages`; records the argv."""

    def __init__(self, pages: dict[int, tuple[int, list | None, str]]):
        self.pages = pages
        self.calls: list[list[str]] = []
        self.envs: list[dict] = []
        self.remaining: int | None = None

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        self.envs.append(kwargs.get("env") or {})
        page = int(argv[-1].split("&page=")[1].split("&")[0])
        status, items, link = self.pages[page]
        exit_code = 0 if status == 200 else 1
        if self.remaining is not None:
            self.remaining -= 1
        return subprocess.CompletedProcess(argv, exit_code,
                                           page_output(status, items, link=link,
                                                       remaining=self.remaining),
                                           "gh: HTTP 304" if status == 304 else "")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        scan_grant.SCAN_STATE_DIR = self.tmp / "grants"
        self.env = mock.patch.dict(os.environ, {
            "CLAUDE_CODE_SESSION_ID": SESSION,
            bs.SNAPSHOT_ROOT_ENV: str(self.tmp / "snap"),
            bs.RECEIPTS_ENV: str(self.tmp / "receipts.jsonl")})
        self.env.start()
        self.budgets = mock.patch.multiple(bs.gh_scan_patterns,
                                           budget=mock.Mock(return_value=(4000, 0.0)),
                                           graphql_budget=mock.Mock(return_value=(4900, 0.0)))
        self.budgets.start()

    def tearDown(self):
        self.budgets.stop()
        self.env.stop()
        scan_grant.SCAN_STATE_DIR = None

    def grant(self, letter="H", scope="open-issues", session=SESSION):
        scan_grant.write(letter, scope, session, f"SCAN {letter} {scope}: test", "test")

    def args(self, **kw):
        base = {"repo": "H", "scope": "open-issues", "fields": None, "max_pages": 10,
                "dry_run": False}
        base.update(kw)
        return argparse.Namespace(**base)

    def run_scan(self, runner, **kw):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = bs.run(self.args(**kw), runner=runner)
        return code, out.getvalue(), err.getvalue()

    def receipts(self):
        path = self.tmp / "receipts.jsonl"
        return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []


class Grammar(unittest.TestCase):
    def test_16_a_known_letter_with_an_unknown_scope_is_refused(self):
        self.assertIsInstance(scan_grant.parse("SCAN H everything: x"), str)

    def test_12_a_cross_account_letter_is_refused(self):
        self.assertIn("another account", scan_grant.parse("SCAN K open-issues: x"))

    def test_11_malformed_lines_are_refused(self):
        for line in ("scan H open-issues: x", "SCAN H open-issues:", "  SCAN H open-issues: x",
                     "SCAN H open-issues x"):
            self.assertIsInstance(scan_grant.parse(line), str, line)

    def test_11b_a_lowercase_repo_letter_is_refused(self):
        """Preclose pass 2, survivor 1: AC1's lowercase rule covers the letter too."""
        self.assertIsInstance(scan_grant.parse("SCAN f open-issues: x"), str)

    def test_a_valid_line_parses(self):
        self.assertEqual(scan_grant.parse("SCAN H milestone=8: release"),
                         ("H", "milestone=8", "release"))

    # harmonic-forge#1939: an optional state suffix on the milestone scope only.
    def test_the_milestone_state_suffix_parses_and_renders(self):
        for suffix, state in (("", "open"), (":all", "all"), (":closed", "closed")):
            scope = f"milestone=8{suffix}"
            self.assertEqual(scan_grant.parse(f"SCAN H {scope}: release closure"),
                             ("H", scope, "release closure"))
            path = bs.list_path(REPO, scope, 1)
            self.assertIn(f"state={state}&", path)
            self.assertIn("&milestone=8", path)
            self.assertNotIn(":", path.split("?", 1)[1])

    def test_the_suffix_is_refused_anywhere_else(self):
        for line in ("SCAN H milestone=8:open2: x", "SCAN H open-issues:all: x",
                     "SCAN H label=bug:all: x", "SCAN H milestone=8:all:closed: x"):
            self.assertIsInstance(scan_grant.parse(line), str, line)

    def test_a_suffix_with_no_reason_is_not_read_as_the_open_scope(self):
        for line in ("SCAN H milestone=8:closed", "SCAN H milestone=8:all"):
            self.assertIsInstance(scan_grant.parse(line), str, line)


class Scan(Base):
    def test_1_no_grant_is_refused_naming_the_line(self):
        code, _, err = self.run_scan(Runner({}))
        self.assertEqual(code, 2)
        self.assertIn("SCAN H open-issues: <reason>", err)
        self.assertEqual(self.receipts()[-1]["outcome"], "refused")

    def test_2_a_grant_for_another_scope_is_refused(self):
        self.grant(scope="open-prs")
        self.assertEqual(self.run_scan(Runner({}))[0], 2)

    def test_3_a_grant_for_another_repo_is_refused(self):
        self.grant(letter="F")
        self.assertEqual(self.run_scan(Runner({}))[0], 2)

    def test_15_a_grant_from_another_session_is_refused(self):
        self.grant(session="sess-other")
        self.assertEqual(self.run_scan(Runner({}))[0], 2)

    def test_4_the_floor_refuses_with_both_budgets_and_the_estimate(self):
        self.grant()
        bs.gh_scan_patterns.budget.return_value = (1005, 0.0)
        code, _, err = self.run_scan(Runner({}))
        self.assertEqual(code, 2)
        for text in ("1005", "10 page(s)", "4900"):
            self.assertIn(text, err)

    def test_an_unknown_rest_budget_refuses(self):
        self.grant()
        bs.gh_scan_patterns.budget.return_value = None
        self.assertEqual(self.run_scan(Runner({}))[0], 2)

    def test_a_scan_writes_a_snapshot_and_drops_pull_requests(self):
        self.grant()
        runner = Runner({1: (200, [{"number": 1}, {"number": 2, "pull_request": {}}],
                             '<x?page=2>; rel="next"'),
                         2: (200, [{"number": 3}], "")})
        code, out, _ = self.run_scan(runner)
        self.assertEqual(code, 0)
        snap = json.loads(Path(out.strip()).read_text())
        self.assertEqual([i["number"] for p in snap["pages"] for i in p["items"]], [1, 3])
        self.assertEqual(self.receipts()[-1]["pages_fetched"], 2)
        self.assertTrue(all(e.get("GH_SHIM_CALLER") == "bounded_scan" for e in runner.envs))

    def test_5_a_fresh_snapshot_makes_no_call(self):
        self.grant()
        self.run_scan(Runner({1: (200, [{"number": 1}], "")}))
        runner = Runner({})
        code, _, _ = self.run_scan(runner)
        self.assertEqual((code, runner.calls), (0, []))
        self.assertEqual(self.receipts()[-1]["outcome"], "served-from-snapshot")

    def test_6_a_stale_snapshot_reuses_304_pages(self):
        self.grant()
        self.run_scan(Runner({1: (200, [{"number": 1}], "")}))
        path = bs.snapshot_path(REPO, "open-issues")
        snap = json.loads(path.read_text())
        snap["fetched_at"] = 0
        path.write_text(json.dumps(snap))
        runner = Runner({1: (304, None, "")})
        code, out, _ = self.run_scan(runner)
        self.assertEqual(code, 0)
        self.assertIn("If-None-Match: W/\"e1\"", " ".join(runner.calls[0]))
        self.assertEqual(self.receipts()[-1]["pages_304"], 1)
        self.assertEqual(json.loads(Path(out.strip()).read_text())["pages"][0]["items"],
                         [{"number": 1}])

    def test_17_a_304_with_gh_exit_1_is_unchanged_not_an_error(self):
        self.test_6_a_stale_snapshot_reuses_304_pages()
        self.assertEqual(self.receipts()[-1]["outcome"], "ok")

    def test_18_max_pages_truncates_and_a_shrunk_list_drops_its_tail(self):
        """Preclose pass 2, survivor 4: a stale 3-page snapshot refreshed when the
        list has shrunk to one page keeps one page, never the cached tail."""
        self.grant()
        code, out, _ = self.run_scan(Runner({1: (200, [{"number": 1}], '<x>; rel="next"'),
                                             2: (200, [{"number": 2}], "")}), max_pages=1)
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(Path(out.strip()).read_text())["truncated"])
        self.assertTrue(self.receipts()[-1]["truncated"])
        path = bs.snapshot_path(REPO, "open-issues")
        path.write_text(json.dumps({"fetched_at": 0, "truncated": False, "pages": [
            {"etag": f'W/"p{n}"', "link": '<x>; rel="next"' if n < 3 else "",
             "items": [{"number": n}]} for n in (1, 2, 3)]}))
        code, _, _ = self.run_scan(Runner({1: (200, [{"number": 1}], "")}))
        self.assertEqual(code, 0)
        self.assertEqual([p["items"] for p in json.loads(path.read_text())["pages"]],
                         [[{"number": 1}]])

    def test_3b_other_fields_never_get_a_cached_projection(self):
        """Preclose pass 1, survivor 3: a snapshot made with --fields number is not
        served to a run asking for number,title."""
        self.grant()
        self.run_scan(Runner({1: (200, [{"number": 1, "title": "a"}], "")}), fields="number")
        runner = Runner({1: (200, [{"number": 1, "title": "a"}], "")})
        code, out, _ = self.run_scan(runner, fields="number,title")
        self.assertEqual(code, 0)
        self.assertEqual(len(runner.calls), 1)
        items = json.loads(Path(out.strip()).read_text())["pages"][0]["items"]
        self.assertEqual(items, [{"number": 1, "title": "a"}])

    def test_4b_the_temporary_name_is_unique_to_the_run(self):
        """Preclose pass 2, survivor 3: with the shared `<snapshot>.tmp` name taken
        (here by a directory, as another run's leftover), a run still installs
        its snapshot, because it never writes that shared name."""
        self.grant()
        path = bs.snapshot_path(REPO, "open-issues")
        path.parent.mkdir(parents=True, exist_ok=True)
        (path.parent / (path.name + ".tmp")).mkdir()
        code, _, _ = self.run_scan(Runner({1: (200, [{"number": 1}], "")}))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(path.read_text())["pages"][0]["items"], [{"number": 1}])

    def test_4c_a_truncated_snapshot_is_not_served_to_a_larger_run(self):
        """Preclose pass 2, survivor 2: a fresh snapshot cut at --max-pages 1 is not
        served to a default run, which fetches again and records truncated false."""
        self.grant()
        pages = {1: (200, [{"number": 1}], '<x>; rel="next"'), 2: (200, [{"number": 2}], "")}
        self.run_scan(Runner(pages), max_pages=1)
        runner = Runner(pages)
        code, out, _ = self.run_scan(runner)
        self.assertEqual(code, 0)
        self.assertEqual(len(runner.calls), 2)
        self.assertFalse(json.loads(Path(out.strip()).read_text())["truncated"])
        runner = Runner(pages)
        self.run_scan(runner, max_pages=1)
        self.assertEqual(len(runner.calls), 0)  # a complete snapshot serves any run
        self.assertFalse(self.receipts()[-1]["truncated"])

    def test_4d_star_is_never_a_field_name(self):
        """Preclose pass 2, survivor 6: --fields '*' is the all-fields run, so a later
        all-fields run is never served a {'*': None} projection."""
        self.grant()
        self.run_scan(Runner({1: (200, [{"number": 1, "title": "a"}], "")}), fields="*")
        code, out, _ = self.run_scan(Runner({1: (200, [], "")}))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(Path(out.strip()).read_text())["pages"][0]["items"],
                         [{"number": 1, "title": "a"}])

    def test_4e_rest_after_is_the_last_response_header_not_the_cache(self):
        """Preclose pass 2, survivor 5: the cached budget() still says 4000; the
        receipt's rest_after is the last page's X-Ratelimit-Remaining."""
        self.grant()
        runner = Runner({1: (200, [{"number": 1}], '<x>; rel="next"'),
                         2: (200, [{"number": 2}], "")})
        runner.remaining = 3990
        self.run_scan(runner)
        receipt = self.receipts()[-1]
        self.assertEqual((receipt["rest_before"], receipt["rest_after"]), (4000, 3988))

    def test_4e2_both_graphql_readings_are_fresh(self):
        """harmonic-forge#2164: a figure from the record would charge the scan with other sessions' use."""
        self.grant()
        live = iter([(4198, 0.0), (4197, 0.0)])
        with mock.patch.object(bs.gh_scan_patterns, "graphql_budget",
                               side_effect=lambda fresh=False: next(live) if fresh else (4799, 0.0)):
            self.run_scan(Runner({1: (200, [], "")}))
        receipt = self.receipts()[-1]
        self.assertEqual((receipt["graphql_before"], receipt["graphql_after"]), (4198, 4197))

    def test_4f_a_refusal_receipt_carries_after_budgets(self):
        self.run_scan(Runner({}))
        receipt = self.receipts()[-1]
        self.assertEqual(receipt["outcome"], "refused")
        self.assertIn("rest_after", receipt)

    def test_7_every_run_writes_a_receipt(self):
        self.run_scan(Runner({}))
        self.grant()
        self.run_scan(Runner({1: (200, [], "")}))
        self.assertEqual([r["outcome"] for r in self.receipts()], ["refused", "ok"])

    def test_a_failed_page_leaves_the_snapshot_as_it_was(self):
        self.grant()
        code, _, _ = self.run_scan(Runner({1: (500, None, "")}))
        self.assertEqual(code, 1)
        self.assertFalse(bs.snapshot_path(REPO, "open-issues").exists())


class Shim(Base):
    PATH = "repos/vitalharmony/hrse/issues?state=open&per_page=100&page=1"

    def setUp(self):
        super().setUp()
        self.shim = _load_shim()

    def test_8_the_marker_without_a_grant_is_not_admitted(self):
        self.assertFalse(self.shim._bounded_scan_admitted(["api", "-i", self.PATH]))

    def test_9_the_marker_with_a_grant_for_that_repo_is_admitted(self):
        self.grant()
        self.assertTrue(self.shim._bounded_scan_admitted(["api", "-i", self.PATH]))
        self.assertTrue(self.shim._bounded_scan_admitted(
            ["api", "-i", "-H", 'If-None-Match: W/"x"', self.PATH]))

    def test_10_a_grant_for_another_repo_is_not_admitted(self):
        self.grant(letter="F")
        self.assertFalse(self.shim._bounded_scan_admitted(["api", "-i", self.PATH]))

    def test_14_other_shapes_are_never_admitted(self):
        self.grant()
        for argv in (["issue", "list", "-R", REPO], ["api", "graphql", "-f", "query=x"],
                     ["api", "-X", "POST", self.PATH], ["api", self.PATH, "--paginate"]):
            self.assertFalse(self.shim._bounded_scan_admitted(argv), argv)

    def test_15b_no_session_is_not_admitted(self):
        self.grant()
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": ""}):
            self.assertFalse(self.shim._bounded_scan_admitted(["api", "-i", self.PATH]))

    def test_13_the_touch_file_is_honored_before_the_marker_check(self):
        """Preclose pass 1, survivor 6: run the shim. With a fresh touch file and the
        bounded_scan marker but no grant, the real gh is exec'd, not refused."""
        execs = []
        with mock.patch.object(self.shim.os, "execv", side_effect=lambda p, a: execs.append(a)), \
                mock.patch.object(sys, "argv", ["gh", "api", "-i",
                                                "repos/vitalharmony/hrse/issues?state=all"]), \
                mock.patch.dict(os.environ, {**{k: v for k, v in os.environ.items()
                                                 if k not in ("GH_TOKEN", "GITHUB_TOKEN",
                                                              "GH_CONFIG_DIR", "GH_ACCT_HOME")},
                                              "GH_SHIM_CALLER": "bounded_scan"}, clear=True), \
                mock.patch("gh_scan_patterns.consume_override", return_value=True):
            self.shim.main()
        self.assertEqual(len(execs), 1)

    def test_1b_a_grant_admits_only_its_own_scope_path(self):
        """Preclose pass 1, survivor 1: a label=foo grant never admits state=all,
        an unlabelled list or pulls of the same repo."""
        self.grant(scope="label=foo")
        granted = bs.list_path(REPO, "label=foo", 3)
        self.assertTrue(self.shim._bounded_scan_admitted(["api", "-i", granted]))
        for path in ("repos/vitalharmony/hrse/issues?state=all&per_page=100&page=1",
                     bs.list_path(REPO, "open-issues", 1), bs.list_path(REPO, "open-prs", 1),
                     granted + "&state=closed"):
            self.assertFalse(self.shim._bounded_scan_admitted(["api", "-i", path]), path)

    def test_1c_an_open_milestone_grant_never_admits_its_closed_path(self):
        """harmonic-forge#1939 AC2: the suffix is admitted only under a grant
        naming that exact scope."""
        self.grant(scope="milestone=9")
        self.assertTrue(self.shim._bounded_scan_admitted(["api", "-i", bs.list_path(REPO, "milestone=9", 1)]))
        for scope in ("milestone=9:all", "milestone=9:closed"):
            path = bs.list_path(REPO, scope, 1)
            self.assertFalse(self.shim._bounded_scan_admitted(["api", "-i", path]), path)




class AuthorizeScan(unittest.TestCase):
    """Preclose pass 1, survivor 5: the hook's SCAN line handling, driven through
    expand_lane_shorthand.authorize_scan itself, not the grant store."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        scan_grant.SCAN_STATE_DIR = self.tmp / "grants"
        import expand_lane_shorthand  # noqa: PLC0415
        self.hook = expand_lane_shorthand

    def tearDown(self):
        scan_grant.SCAN_STATE_DIR = None

    def granted(self, session=SESSION):
        return scan_grant.live(REPO, "open-issues", session) is not None

    def test_a_first_line_scan_writes_one_grant_for_this_session(self):
        receipt = self.hook.authorize_scan("SCAN H open-issues: tune-up", SESSION)
        self.assertIn("may be scanned", receipt)
        self.assertTrue(self.granted())
        self.assertFalse(self.granted("sess-other"))

    def test_quoted_fenced_second_line_and_lowercase_write_nothing(self):
        for prompt in ("> SCAN H open-issues: quoted", "```\nSCAN H open-issues: fenced\n```",
                       "hello\nSCAN H open-issues: second", "scan H open-issues: lower",
                       "  SCAN H open-issues: indented"):
            receipt = self.hook.authorize_scan(prompt, SESSION)
            self.assertIn("REFUSED", receipt, prompt)
            self.assertFalse(self.granted(), prompt)

    def test_a_provenance_refusal_writes_nothing(self):
        with mock.patch.object(self.hook, "_provenance_refusal", return_value="not operator-typed"):
            receipt = self.hook.authorize_scan("SCAN H open-issues: x", SESSION)
        self.assertIn("not operator-typed", receipt)
        self.assertFalse(self.granted())

    def test_no_session_writes_nothing(self):
        self.assertIn("no session id", self.hook.authorize_scan("SCAN H open-issues: x", None))
        self.assertFalse(self.granted())

    def test_a_prompt_without_scan_returns_nothing(self):
        self.assertEqual(self.hook.authorize_scan("BATCH H1 please", SESSION), "")



class GrantStoresUtc(Base):
    """harmonic-forge#1956: a grant written with a local-offset `now` stores UTC instants."""

    def test_local_offset_now_stores_utc_and_ttl_is_honored_at_the_utc_moment(self):
        local = datetime(2026, 12, 15, 8, 9, tzinfo=timezone(timedelta(hours=-8)))
        grant = scan_grant.write("H", "open-issues", SESSION, "SCAN H open-issues: x", "x", local)
        self.assertEqual(grant["created_at"], "2026-12-15T16:09:00Z")
        expiry = datetime(2026, 12, 15, 16, 9, tzinfo=timezone.utc) + timedelta(hours=scan_grant.TTL_HOURS)
        self.assertEqual(grant["expires_at"], expiry.strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertIsNotNone(scan_grant.live(REPO, "open-issues", SESSION, expiry - timedelta(minutes=1)))
        self.assertIsNone(scan_grant.live(REPO, "open-issues", SESSION, expiry + timedelta(minutes=1)))


class RealStoreGuard(unittest.TestCase):
    """Epoch pass 1, survivor 4 (harmonic-forge#1639): with the store left at
    its default, a test process never writes it, through the guard that moved
    below the dry-run stop in `scan_grant.write`. HOME and REAL_SCAN_DIR point
    at a temp dir so that even a broken guard writes there."""

    def test_scan_never_writes_real_store(self):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home, True)
        real = home / ".claude" / "state" / "scan"
        with mock.patch.dict(os.environ, {"HOME": str(home)}), \
                mock.patch.object(scan_grant, "SCAN_STATE_DIR", None), \
                mock.patch.object(scan_grant, "STATE_RELPATH", Path(".claude/state/scan")), \
                mock.patch.object(scan_grant, "REAL_SCAN_DIR", real):
            self.assertEqual(scan_grant.state_dir(), real)
            with self.assertRaises(OSError):
                scan_grant.write("H", "open-issues", SESSION, "SCAN H open-issues: x", "x")
            self.assertEqual(scan_grant.write("H", "open-issues", SESSION, "l", "x",
                                              dry_run=True)["scope"], "open-issues")
        self.assertEqual(list(home.rglob("*")), [])


class ReceiptNamesTheCause(Base):
    """harmonic-forge#1378 AC2: a refused page's receipt says why."""

    def test_a_shim_refusal_reaches_the_receipt_detail(self):
        self.grant()

        def refusing(argv, **kwargs):
            return subprocess.CompletedProcess(
                argv, 3, "", "gh-shim: bounded_scan not admitted: no CLAUDE_CODE_SESSION_ID\n"
                "gh-shim: refused (scan)\n")
        code, _, err = self.run_scan(refusing)
        self.assertEqual(code, 1)
        detail = self.receipts()[-1]["detail"]
        self.assertIn("HTTP unreadable", detail)
        self.assertIn("bounded_scan not admitted: no CLAUDE_CODE_SESSION_ID", detail)
        self.assertIn("bounded_scan not admitted", err)


_FAKE_GH = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_GH_LOG"
printf 'HTTP/2.0 200 OK\\nX-Ratelimit-Remaining: 4000\\nX-Ratelimit-Reset: 4102444800\\nEtag: W/"t"\\n\\n[]'
"""


class ShimThroughASymlink(unittest.TestCase):
    """harmonic-forge#1378 AC1/AC3: the real shim, run as a subprocess through a
    symlink, the way `~/.local/bin/gh` invokes it. The symlink's directory has no
    `../hooks`, so resolving imports from the link (the defect) cannot pass."""

    SCOPES = ("open-issues", "open-prs", "milestone=9", "milestone=9:all", "milestone=9:closed", "label=bug")

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.bindir = self.tmp / "linkbin"
        self.bindir.mkdir()
        (self.bindir / "gh").symlink_to(HERE / "gh_shim")
        fakebin = self.tmp / "fakebin"
        fakebin.mkdir()
        fake = fakebin / "gh"
        fake.write_text(_FAKE_GH)
        fake.chmod(0o755)
        self.log = self.tmp / "fake_gh.log"
        # The link, then the fake gh, ahead of every directory holding a real gh.
        path = os.pathsep.join([str(self.bindir), str(fakebin),
                                str(Path(sys.executable).parent), "/usr/bin", "/bin"])
        # Pitch change 1: HARMONIC_FORGE_TESTING is deliberately absent. Under a temp
        # HOME it makes scan_grant refuse every grant, which would hide the defect.
        self.env = {"HOME": str(self.home), "PATH": path, "GH_SHIM_CALLER": "bounded_scan",
                    "CLAUDE_CODE_SESSION_ID": SESSION, "FAKE_GH_LOG": str(self.log)}
        self._saved_dir = scan_grant.SCAN_STATE_DIR
        scan_grant.SCAN_STATE_DIR = self.home / ".claude" / "state" / "scan"

    def tearDown(self):
        scan_grant.SCAN_STATE_DIR = self._saved_dir

    def grant(self, letter="H", scope="open-issues"):
        scan_grant.write(letter, scope, SESSION, f"SCAN {letter} {scope}: test", "test")

    def call(self, path, gh=None):
        return subprocess.run([str(gh or self.bindir / "gh"), "api", "-i", path],
                              env=self.env, capture_output=True, text=True, timeout=60)

    def reached_real_gh(self, path):
        return self.log.exists() and any(path in line for line in self.log.read_text().splitlines())

    def test_each_granted_scope_is_admitted_through_the_symlink(self):
        for scope in self.SCOPES:
            self.grant(scope=scope)
            path = bs.list_path(REPO, scope, 1)
            done = self.call(path)
            self.assertEqual(done.returncode, 0, (scope, done.stderr))
            self.assertIn("HTTP/2.0 200", done.stdout, scope)
            self.assertTrue(self.reached_real_gh(path), scope)

    def test_no_grant_is_refused_and_the_failing_check_is_named(self):
        path = bs.list_path(REPO, "open-issues", 1)
        done = self.call(path)
        self.assertEqual(done.returncode, 3)
        self.assertIn("bounded_scan not admitted: no live SCAN grant", done.stderr)
        self.assertFalse(self.reached_real_gh(path))

    def test_another_scopes_grant_is_refused(self):
        self.grant(scope="open-issues")
        path = bs.list_path(REPO, "milestone=9", 1)
        done = self.call(path)
        self.assertEqual(done.returncode, 3)
        self.assertFalse(self.reached_real_gh(path))

    def test_another_repos_grant_is_refused(self):
        self.grant(letter="F", scope="open-issues")
        path = bs.list_path(REPO, "open-issues", 1)
        done = self.call(path)
        self.assertEqual(done.returncode, 3)
        self.assertFalse(self.reached_real_gh(path))

    def test_an_import_failure_is_refused_and_named(self):
        # A copy (not a link) with no ../hooks beside it: scan_grant cannot import.
        lone = self.tmp / "lone"
        lone.mkdir()
        shutil.copy2(HERE / "gh_shim", lone / "gh_shim")
        shutil.copy2(HERE / "gh_scan_patterns.py", lone / "gh_scan_patterns.py")
        self.grant()
        path = bs.list_path(REPO, "open-issues", 1)
        done = self.call(path, gh=lone / "gh_shim")
        # harmonic-forge#1447 reforge: with no hooks dir the close/merge gate
        # cannot import either, and it refuses every `gh api` first (exit 4).
        self.assertEqual(done.returncode, 4)
        self.assertIn("close/merge gate internal error", done.stderr)
        self.assertFalse(self.reached_real_gh(path))

    def test_a_module_beside_the_symlink_never_shadows_the_shims_own(self):
        # Pitch change 3: main() must import from the real directory, not the link's.
        (self.bindir / "gh_scan_patterns.py").write_text(
            "import sys\nprint('SHADOWED', file=sys.stderr)\n")
        self.grant()
        done = self.call(bs.list_path(REPO, "open-issues", 1))
        self.assertNotIn("SHADOWED", done.stderr)
        self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == "__main__":
    unittest.main()
