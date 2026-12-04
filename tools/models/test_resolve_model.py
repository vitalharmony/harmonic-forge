"""Tests for resolve_model.py (harmonic-forge#938)."""

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import resolve_model as rm

# Today's catalog shape (2026-10-07), `upgrade` written explicitly as null,
# plus two priority-0 Sol entries the visibility and upgrade filters must skip.
# The Sol rows are NOT in priority order, so taking the first match fails.
CATALOG = {"models": [
    {"slug": "gpt-5.6-sol", "visibility": "list", "priority": 5, "upgrade": None},
    {"slug": "gpt-6.1-sol", "visibility": "list", "priority": 1, "upgrade": None},
    {"slug": "gpt-6-sol", "visibility": "list", "priority": 3, "upgrade": None},
    {"slug": "gpt-6-luna", "visibility": "list", "priority": 4, "upgrade": None},
    {"slug": "gpt-5.6-luna", "visibility": "list", "priority": 9, "upgrade": None},
    {"slug": "gpt-5.6-terra", "visibility": "list", "priority": 7, "upgrade": None},
    {"slug": "gpt-5.5", "visibility": "hide", "priority": 13,
     "upgrade": {"model": "gpt-6.1-sol"}},
    {"slug": "gpt-6.2-sol", "visibility": "hide", "priority": 0, "upgrade": None},
    {"slug": "gpt-6.3-sol", "visibility": "list", "priority": 0,
     "upgrade": {"model": "gpt-6.1-sol"}},
]}


def _completed(stdout="", returncode=0):
    return subprocess.CompletedProcess(["codex"], returncode, stdout, "boom")


class _Base(unittest.TestCase):
    def setUp(self):
        # harmonic-forge#1744 (pitch N3): every test reads and writes a
        # temporary cache and telemetry store, never the operator's.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.cache = self.tmp / "model-catalog"
        self.store = self.tmp / "telemetry"
        env = mock.patch.dict(os.environ, {rm.CACHE_ENV: str(self.cache),
                                           "HARMONIC_FORGE_TELEMETRY_STORE": str(self.store)})
        env.start()
        self.addCleanup(env.stop)
        rm.list_codex.cache_clear()
        self.addCleanup(rm.list_codex.cache_clear)
        patcher = mock.patch.object(rm.subprocess, "run",
                                    return_value=_completed(json.dumps(CATALOG)))
        self.run_mock = patcher.start()
        self.addCleanup(patcher.stop)

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = rm.main(list(argv))
        return code, out.getvalue(), err.getvalue()


class CodexSelectionTests(_Base):
    def test_sol_is_lowest_priority_listed_current(self):
        # Also proves the hidden gpt-6.2-sol and upgraded gpt-6.3-sol (both
        # priority 0) are skipped, and that highest-rank is not chosen.
        self.assertEqual(rm.resolve("sol"), "gpt-6.1-sol")

    def test_luna(self):
        self.assertEqual(rm.resolve("luna"), "gpt-6-luna")

    def test_terra(self):
        # Resolves only because `upgrade: null` reads as no upgrade.
        self.assertEqual(rm.resolve("terra"), "gpt-5.6-terra")

    def test_family_with_no_current_model_is_lookup_error(self):
        with self.assertRaises(LookupError):
            rm.resolve("astra")

    def test_list_runs_the_binary_once(self):
        code, out, _ = self.cli("--list")
        self.assertEqual(code, 0)
        # The full call, timeout included: a mock raising TimeoutExpired
        # cannot tell whether the real call carries the timeout at all.
        self.run_mock.assert_called_once_with(
            ["codex", "debug", "models"], capture_output=True, text=True,
            timeout=rm.CODEX_TIMEOUT_SECONDS)
        self.assertIn("sol\tgpt-6.1-sol", out.splitlines())
        self.assertIn("astra\t-", out.splitlines())


class AliasTests(_Base):
    def test_opus(self):
        self.assertEqual(rm.resolve("opus"), "opus")
        self.run_mock.assert_not_called()


class CliTests(_Base):
    def test_sol_prints_id(self):
        self.assertEqual(self.cli("sol")[:2], (0, "gpt-6.1-sol\n"))

    def test_unknown_family_exits_2(self):
        self.assertEqual(self.cli("nosuch")[0], 2)

    def test_lister_failure_exits_1(self):
        self.run_mock.return_value = _completed("", returncode=3)
        code, out, err = self.cli("sol")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("exited 3", err)

    def test_lister_timeout_exits_1(self):
        self.run_mock.side_effect = subprocess.TimeoutExpired("codex", 30)
        self.assertEqual(self.cli("sol")[0], 1)


class CacheTests(_Base):
    """harmonic-forge#1744: the last good answer, per family."""

    def events(self):
        return [json.loads(line) for part in self.store.rglob("*.jsonl")
                for line in part.read_text().splitlines()]

    def fail_next(self):
        rm.list_codex.cache_clear()
        self.run_mock.return_value = _completed("", returncode=3)

    def test_a_success_writes_the_cache_and_nothing_else(self):
        self.assertEqual(self.cli("sol")[0], 0)
        cached = json.loads((self.cache / "sol.json").read_text())
        self.assertEqual((cached["family"], cached["model"]), ("sol", "gpt-6.1-sol"))
        self.assertEqual(self.events(), [])
        self.assertEqual([p.name for p in self.cache.iterdir()], ["sol.json"], "no temp file left")

    def test_ac1_a_failed_lookup_prints_the_cached_id_and_exits_0(self):
        self.cli("sol")
        self.fail_next()
        code, out, err = self.cli("sol")
        self.assertEqual((code, out), (0, "gpt-6.1-sol\n"))
        self.assertIn("catalog lookup failed (exit", err)
        self.assertIn("using cached gpt-6.1-sol", err)

    def test_ac1_no_cache_exits_1(self):
        self.fail_next()
        code, out, err = self.cli("sol")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("no cached answer", err)

    def test_ac5_each_failure_emits_one_model_catalog_event(self):
        self.cli("sol")
        self.fail_next()
        self.cli("sol")
        self.fail_next()
        self.run_mock.side_effect = FileNotFoundError("codex")
        with mock.patch.object(rm, "CACHE_ENV", "UNSET_IN_THIS_TEST"), \
                mock.patch.object(rm, "REAL_CACHE_DIR", self.tmp / "absent"):
            self.cli("sol")
        got = [(e["source"], e["event_type"], e["attrs"]["family"], e["attrs"]["reason"],
                e["attrs"]["model_used"]) for e in self.events()]
        self.assertEqual(sorted(got), sorted([
            ("model-catalog", "model-catalog.fallback", "sol", "exit", "gpt-6.1-sol"),
            ("model-catalog", "model-catalog.unresolved", "sol", "codex-missing", "")]))
        self.assertTrue(all(isinstance(e["attrs"]["detail"], str) and len(e["attrs"]["detail"]) < 200
                            for e in self.events()))

    def test_ac5_the_event_carries_the_cache_age_and_the_first_detail_line(self):
        """Preclose pass 1, rows 4 and 5."""
        self.cache.mkdir()
        then = (rm._now() - rm.datetime.timedelta(seconds=100)).isoformat()
        (self.cache / "sol.json").write_text(json.dumps(
            {"family": "sol", "model": "gpt-old", "resolved_at": then}))
        self.fail_next()
        self.run_mock.return_value = subprocess.CompletedProcess(
            ["codex"], 3, "", "auth expired\nsecond line")
        self.cli("sol")
        (event,) = self.events()
        self.assertTrue(100 <= event["attrs"]["cache_age_s"] <= 110, event["attrs"])
        self.assertEqual(event["attrs"]["detail"], "codex debug models exited 3: auth expired")
        self.assertIn("event_at", event["attrs"])

    def test_two_failures_in_one_second_are_two_events(self):
        """Preclose pass 1, row 9: the subject id carries the reason and the
        precise time, so neither event is deduplicated away."""
        self.cli("sol")
        for side in (FileNotFoundError("codex"), subprocess.TimeoutExpired("codex", 30)):
            self.fail_next()
            self.run_mock.side_effect = side
            self.cli("sol")
        self.assertEqual(sorted(e["attrs"]["reason"] for e in self.events()), ["codex-missing", "hung"])

    def test_since_is_the_last_good_lookup_read_before_the_lookup(self):
        """Sticky-wicket PATCH: the failure is stamped with the outage it
        began in, even if another session succeeds during the lookup."""
        self.cli("sol")
        before = json.loads((self.cache / "sol.json").read_text())["resolved_at"]

        def other_session_succeeds_then_this_lookup_fails(*_a, **_k):
            rm.write_cache("sol", "gpt-other")
            raise RuntimeError("codex debug models exited 3: boom")
        rm.list_codex.cache_clear()
        with mock.patch.dict(rm.PROVIDERS["codex"], {"lister": other_session_succeeds_then_this_lookup_fails}):
            self.cli("sol")
        self.assertEqual([e["attrs"]["since"] for e in self.events()], [before])

    def test_since_is_none_with_no_cache_or_no_resolved_at(self):
        """Pitch-inspection change 1: a cache missing resolved_at stamps "none"
        and never raises out of the fallback."""
        self.fail_next()
        self.cli("sol")
        self.cache.mkdir(exist_ok=True)
        (self.cache / "sol.json").write_text(json.dumps({"family": "sol", "model": "gpt-old"}))
        self.fail_next()
        code, out, _err = self.cli("sol")
        self.assertEqual((code, out), (0, "gpt-old\n"))
        self.assertEqual([e["attrs"]["since"] for e in self.events()], ["none", "none"])

    def test_two_same_reason_failures_in_one_second_are_two_events(self):
        """Pass 2 row 5: the precise time keeps them apart even with one
        reason."""
        self.cli("sol")
        moments = iter([rm.datetime.datetime(2026, 12, 4, 1, 0, 0, n, tzinfo=rm.datetime.timezone.utc)
                        for n in range(1, 100)])
        with mock.patch.object(rm, "_now", side_effect=lambda: next(moments)):
            for _ in range(2):
                self.fail_next()
                self.cli("sol")
        self.assertEqual([e["attrs"]["reason"] for e in self.events()], ["exit", "exit"])

    def test_ac1_the_cache_is_replaced_atomically(self):
        """Preclose pass 1, row 6: written to a temporary file in the cache
        directory and moved into place with os.replace."""
        seen = []
        real = rm.os.replace

        def spy(src, dst):
            seen.append((Path(src).parent, Path(dst)))
            return real(src, dst)
        with mock.patch.object(rm.os, "replace", side_effect=spy):
            self.cli("sol")
        self.assertEqual(seen, [(self.cache, self.cache / "sol.json")])

    def test_the_reason_class_comes_from_the_exception_type(self):
        cases = {"codex-missing": FileNotFoundError("codex"),
                 "hung": subprocess.TimeoutExpired("codex", 30), "exit": RuntimeError("exited 3"),
                 "unparseable": json.JSONDecodeError("x", "", 0), "no-model": LookupError("none")}
        for reason, exc in cases.items():
            with self.subTest(reason):
                self.assertEqual(rm.reason_class(exc), reason)
        self.assertEqual(rm.reason_class(KeyError("models")), "unparseable")

    def test_resolve_stays_strict_with_a_cache(self):
        """An in-process caller (sticky_receipt record --xf) is never handed
        an older id silently."""
        self.cli("sol")
        self.fail_next()
        with self.assertRaises(RuntimeError):
            rm.resolve("sol")

    def test_an_alias_family_is_never_cached(self):
        self.assertEqual(self.cli("opus")[:2], (0, "opus\n"))
        self.assertFalse(self.cache.exists())

    def test_n3_a_test_process_never_writes_the_real_cache(self):
        real = self.tmp / "real-cache"
        with mock.patch.dict(os.environ), mock.patch.object(rm, "REAL_CACHE_DIR", real):
            os.environ.pop(rm.CACHE_ENV, None)
            code, _out, err = self.cli("sol")
        self.assertEqual(code, 0)
        self.assertFalse(real.exists(), "a test wrote the real cache")
        self.assertIn("not writing the real cache", err)

    def test_an_unreadable_or_foreign_cache_is_no_cache(self):
        self.cache.mkdir()
        for body in ("not json", json.dumps({"family": "luna", "model": "gpt-x"}),
                     json.dumps({"family": "sol", "model": "  "})):
            with self.subTest(body=body):
                (self.cache / "sol.json").write_text(body)
                self.fail_next()
                self.assertEqual(self.cli("sol")[0], 1)


class RegistryTests(unittest.TestCase):
    def test_every_family_maps_to_a_registered_provider(self):
        for family, provider in rm.FAMILIES.items():
            with self.subTest(family=family):
                self.assertIn(provider, rm.PROVIDERS)
                self.assertIsNotNone(rm.PROVIDERS[provider])

    def test_alias_providers_cover_their_families(self):
        for family, provider in rm.FAMILIES.items():
            shape = rm.PROVIDERS[provider]
            if "aliases" in shape:
                with self.subTest(family=family):
                    self.assertIn(family, shape["aliases"])

    def test_documented_stub_provider(self):
        self.assertIn("example", rm.PROVIDERS)
        self.assertIsNone(rm.PROVIDERS["example"])


if __name__ == "__main__":
    unittest.main()
