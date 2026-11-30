"""harmonic-forge#1271: a scratch run takes capacity before disk, and a nested one takes none."""
from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
import _scratch  # noqa: E402


class ScratchSlot(unittest.TestCase):
    def setUp(self):
        cache = Path.home() / ".cache"  # the scratch root refuses anything under /tmp
        cache.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=cache, prefix="scratch-slot-test-")
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.dict(os.environ, {"HRSE_SCRATCH_ROOT": tmp.name, "HRSE_SCRATCH_MIN_FREE_GB": "0"})
        patch.start()
        self.addCleanup(patch.stop)

    def _traced(self, order):
        @contextlib.contextmanager
        def slot(prefix, label):
            order.append(("slot", prefix))
            yield

        @contextlib.contextmanager
        def lock(base, label):
            order.append(("lock", label))
            yield

        return mock.patch.object(_scratch, "_heavy_slot", slot), mock.patch.object(_scratch, "_lock", lock)

    def test_capacity_is_taken_before_the_disk_lock(self):
        order: list = []
        a, b = self._traced(order)
        with a, b, _scratch.scratch_dir("t", prefix="kill-check-"):
            pass
        self.assertEqual([k for k, _ in order], ["slot", "lock"])

    def test_a_nested_scratch_takes_neither(self):
        order: list = []
        a, b = self._traced(order)
        with a, b, _scratch.scratch_dir("t", lock=False):
            pass
        self.assertEqual(order, [])

    def _root(self, tmp: Path, *, lane: bool = True, rank: bool = True, name: str = "deployed") -> Path:
        """A fake forge root (`tools/hooks` makes it one) whose stub `heavy_slot` records
        each `slot` call and which `heavy_slot_rank` it imported, as the real tool does."""
        root = tmp / name
        (root / "tools" / "hooks").mkdir(parents=True)
        directory = root / "tools" / "lane"
        directory.mkdir(parents=True)
        if lane:
            (directory / "heavy_slot.py").write_text(
                "import contextlib, sys\nfrom pathlib import Path\n"
                "sys.path.insert(0, str(Path(__file__).resolve().parent))\n"
                "import heavy_slot_rank as rank\ncalls = []\n"
                "def slot(kind, label):\n    calls.append((kind, label))\n    return contextlib.nullcontext()\n")
        if rank:
            (directory / "heavy_slot_rank.py").write_text("")
        return root

    def _env(self, tmp: Path, **extra: str):
        """No real root reachable: HOME and XDG_CONFIG_HOME are fakes."""
        env = {k: v for k, v in os.environ.items() if k not in ("HARMONIC_FORGE_ROOT", "XDG_CONFIG_HOME")}
        env.update({"HOME": str(tmp / "home"), "XDG_CONFIG_HOME": str(tmp / "xdg")}, **extra)
        return mock.patch.dict(os.environ, env, clear=True)

    def _load(self):
        """`_deployed_heavy_slot()`, its stderr, and whether sys.path and the
        `heavy_slot_rank` cache came back unchanged."""
        before, rank = list(sys.path), sys.modules.get("heavy_slot_rank")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            module = _scratch._deployed_heavy_slot()
        return module, err.getvalue(), sys.path == before and sys.modules.get("heavy_slot_rank") is rank

    def test_a_missing_tool_runs_unmanaged(self):
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, self._env(Path(tmp)), contextlib.redirect_stderr(err):
            self.assertIsInstance(_scratch._heavy_slot("l1-post-", "t"), contextlib.nullcontext)
        self.assertIn("running unmanaged", err.getvalue())

    def test_the_kind_follows_the_prefix(self):
        module = mock.Mock()
        with mock.patch.object(_scratch, "_deployed_heavy_slot", return_value=module):
            _scratch._heavy_slot("l1-post-", "t")
            module.slot.assert_called_with("check", "t")
            _scratch._heavy_slot("kill-check-", "t")
            module.slot.assert_called_with("kill", "t")

    def test_the_deployed_copy_is_loaded_not_this_checkouts(self):
        """harmonic-forge#1682 AC2: `_scratch` loads `heavy_slot` and its ranking from
        the deployed root, and leaves `sys.path` as it found it."""
        with tempfile.TemporaryDirectory() as tmp:
            root = self._root(Path(tmp))
            with self._env(Path(tmp), HARMONIC_FORGE_ROOT=str(root)):
                module, err, restored = self._load()
                self.assertIsNotNone(module, err)
                with _scratch._heavy_slot("l1-post-", "t"):
                    pass
            lane = root.resolve() / "tools" / "lane"
            self.assertEqual(Path(module.__file__), lane / "heavy_slot.py")
            self.assertEqual(Path(module.rank.__file__), lane / "heavy_slot_rank.py")
            self.assertTrue(restored)

    def test_instance_toml_forge_root_names_the_deployed_root(self):
        """harmonic-forge#1682 pass-1 S2: with no HARMONIC_FORGE_ROOT, instance.toml
        `forge_root` (harmonic-forge#1526) names the root, not ~/harmonic-forge."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            declared = self._root(tmp, name="declared")
            self._root(tmp / "home", name="harmonic-forge")  # the default, which must lose
            (tmp / "xdg" / "harmonic-forge").mkdir(parents=True)
            (tmp / "xdg" / "harmonic-forge" / "instance.toml").write_text(f'forge_root = "{declared}"\n')
            for case, home in (("default present", tmp / "home"), ("no ~/harmonic-forge", tmp / "empty-home")):
                with self.subTest(case=case), self._env(tmp, HOME=str(home)):
                    module, err, _restored = self._load()
                    self.assertIsNotNone(module, err)
                    self.assertEqual(Path(module.__file__), declared.resolve() / "tools" / "lane" / "heavy_slot.py")

    def test_no_checkout_file_runs_on_the_scratch_admission_path(self):
        """harmonic-forge#1682 sticky-wicket PATCH (pass-2 survivor): with `_scratch.__file__`
        inside a checkout whose instance.py leaves a marker and exits 99, every root
        source loads the deployed copy and the checkout's instance.py never runs; a
        root returned by the checkout's `resolve_forge_root` is never used."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            marker = tmp / "checkout-touched"
            checkout = tmp / "checkout"
            (checkout / "tools" / "settings").mkdir(parents=True)
            (checkout / "tools" / "gh").mkdir(parents=True)
            (checkout / "tools" / "settings" / "instance.py").write_text(
                f"from pathlib import Path\nPath({str(marker)!r}).write_text('x')\n"
                f"def resolve_forge_root(*a, **k):\n    return Path({str(checkout)!r}), 'x'\nraise SystemExit(99)\n")
            root = self._root(tmp, name="root")
            declared = self._root(tmp, name="declared")
            self._root(tmp / "home", name="harmonic-forge")
            (tmp / "xdg" / "harmonic-forge").mkdir(parents=True)
            (tmp / "xdg" / "harmonic-forge" / "instance.toml").write_text(f'forge_root = "{declared}"\n')
            cases = (("HARMONIC_FORGE_ROOT", {"HARMONIC_FORGE_ROOT": str(root)}, root),
                     ("instance.toml forge_root", {}, declared),
                     ("HOME default", {"XDG_CONFIG_HOME": str(tmp / "no-xdg")}, tmp / "home" / "harmonic-forge"))
            for case, extra, expected in cases:
                with self.subTest(case=case), self._env(tmp, **extra), mock.patch.object(
                        _scratch, "__file__", str(checkout / "tools" / "gh" / "_scratch.py")):
                    module, err, _restored = self._load()
                    self.assertIsNotNone(module, err)
                    self.assertEqual(Path(module.__file__), expected.resolve() / "tools" / "lane" / "heavy_slot.py")
                    self.assertFalse(marker.exists())

    def test_the_checkout_under_review_is_never_the_deployed_root(self):
        """harmonic-forge#1682 post-verdict survivors 1 and 3: a root that is `_scratch`'s own
        checkout (a linked worktree, `.git` a file), named directly, through a symlink, or by
        instance.toml, is refused by name before any of its files run, and the run is
        unmanaged. A main worktree (`.git` a directory) is the deployed copy itself and loads."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            marker = tmp / "checkout-touched"
            checkout = self._root(tmp, name="checkout")
            (checkout / ".git").write_text("gitdir: /nonexistent\n")
            (checkout / "tools" / "settings").mkdir(parents=True)
            (checkout / "tools" / "gh").mkdir(parents=True)
            (checkout / "tools" / "settings" / "instance.py").write_text(
                f"from pathlib import Path\nPath({str(marker)!r}).write_text('x')\n")
            (tmp / "link").symlink_to(checkout)
            self._root(tmp / "home", name="harmonic-forge")
            (tmp / "xdg" / "harmonic-forge").mkdir(parents=True)
            (tmp / "xdg" / "harmonic-forge" / "instance.toml").write_text(f'forge_root = "{checkout}"\n')
            cases = (("HARMONIC_FORGE_ROOT", {"HARMONIC_FORGE_ROOT": str(checkout)}),
                     ("HARMONIC_FORGE_ROOT through a symlink", {"HARMONIC_FORGE_ROOT": str(tmp / "link")}),
                     ("instance.toml forge_root", {}))
            for case, extra in cases:
                with self.subTest(case=case), self._env(tmp, **extra), mock.patch.object(
                        _scratch, "__file__", str(checkout / "tools" / "gh" / "_scratch.py")):
                    module, err, _restored = self._load()
                    self.assertIsNone(module)
                    self.assertIn("is the checkout under review", err)
                    self.assertIn("running unmanaged", err)
                    self.assertFalse(marker.exists())
            main = self._root(tmp, name="main")
            (main / ".git").mkdir()
            with self._env(tmp, HARMONIC_FORGE_ROOT=str(main)), mock.patch.object(
                    _scratch, "__file__", str(main / "tools" / "gh" / "_scratch.py")):
                module, err, _restored = self._load()
            self.assertIsNotNone(module, err)
            self.assertEqual(Path(module.__file__), main.resolve() / "tools" / "lane" / "heavy_slot.py")

    def test_a_relative_instance_toml_forge_root_is_refused_by_name(self):
        """harmonic-forge#1682 post-verdict survivor 2: a relative (or non-string) instance.toml
        `forge_root` is refused by name and the run is unmanaged; ~/harmonic-forge, which
        exists, is never silently used in its place."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self._root(tmp / "home", name="harmonic-forge")
            self._root(tmp, name="declared")
            (tmp / "xdg" / "harmonic-forge").mkdir(parents=True)
            for case, value in (("relative", '"declared"'), ("not a string", "7")):
                (tmp / "xdg" / "harmonic-forge" / "instance.toml").write_text(f"forge_root = {value}\n")
                with self.subTest(case=case), self._env(tmp):
                    module, err, _restored = self._load()
                    self.assertIsNone(module)
                    self.assertIn("instance.toml forge_root", err)
                    self.assertIn("is not an absolute path", err)
                    self.assertIn("running unmanaged", err)

    def test_a_cached_checkout_copy_never_stands_in_for_the_deployed_one(self):
        """harmonic-forge#1682 pass-1 S3: a checkout's `heavy_slot` and `heavy_slot_rank`
        already imported in this process do not replace the deployed copy, which
        loads by file path; the cached `heavy_slot_rank` is put back afterward."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            root = self._root(tmp)
            checkout = self._root(tmp, name="checkout") / "tools" / "lane"
            with self._env(tmp, HARMONIC_FORGE_ROOT=str(root)), mock.patch.object(
                    sys, "path", [str(checkout), *sys.path]), mock.patch.dict(sys.modules):
                for name in ("heavy_slot", "heavy_slot_rank"):
                    sys.modules.pop(name, None)
                import heavy_slot  # noqa: PLC0415 -- the checkout's copy, cached on purpose
                cached_rank = sys.modules["heavy_slot_rank"]
                module, err, restored = self._load()
                self.assertIs(sys.modules["heavy_slot_rank"], cached_rank)
            self.assertIsNotNone(module, err)
            self.assertNotEqual(Path(heavy_slot.__file__).parent, Path(module.__file__).parent)
            lane = root.resolve() / "tools" / "lane"
            self.assertEqual(Path(module.__file__), lane / "heavy_slot.py")
            self.assertEqual(Path(module.rank.__file__), lane / "heavy_slot_rank.py")
            self.assertTrue(restored)

    def test_a_checkout_on_sys_path_never_stands_in_for_a_missing_deployed_copy(self):
        """harmonic-forge#1682 pass-1 S3: the deployed copy loads by file path. With it
        missing (either file) and a checkout's `tools/lane` on `sys.path`, the run is
        unmanaged with a warning, and the checkout's copy never loads."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            checkout = self._root(tmp, name="checkout") / "tools" / "lane"
            for case, kwargs in (("no heavy_slot.py", {"lane": False}), ("no heavy_slot_rank.py", {"rank": False})):
                with self.subTest(case=case):
                    root = self._root(tmp / case.replace(" ", "-"), **kwargs)
                    with self._env(tmp, HARMONIC_FORGE_ROOT=str(root)), mock.patch.object(
                            sys, "path", [str(checkout), *sys.path]), mock.patch.dict(sys.modules):
                        for name in ("heavy_slot", "heavy_slot_rank"):
                            sys.modules.pop(name, None)
                        module, err, _restored = self._load()
                        loaded = [m for m in list(sys.modules.values())
                                  if str(getattr(m, "__file__", "") or "").startswith(str(checkout))]
                    self.assertIsNone(module)
                    self.assertIn("heavy-slot: WARNING: deployed", err)
                    self.assertIn("running unmanaged", err)
                    self.assertEqual(loaded, [])


if __name__ == "__main__":
    unittest.main()
