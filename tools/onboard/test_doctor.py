#!/usr/bin/env python3
"""Tests for `doctor` (harmonic-forge#1533). The case numbers are the handoff's.

Hermetic: HOME, the config dir, the bin dir, the forge clone, its origin, the
app repo and its origin are all scratch, and `doctor` runs from a copy of its
code tree under an environment built from nothing. No case prints that environment.
"""
from __future__ import annotations

import ast
import functools
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
import doctor  # noqa: E402
import doctor_forge_checks as forge_checks  # noqa: E402
import forge_onboard_install as foi  # noqa: E402
from _scratch_doctor import DoctorCase  # noqa: E402

#: Spelled out, never read from the code: a check dropped there must fail here.
CHECK_IDS = {
    "forge_root", "checkout_tag", "checkout_clean", "launchers", "platform", "config", "min_version",
    "lane_env", "worktrees", "lane_tokens", "newer_tag", "gh_login", "inhibitor", "wsl_mount", "origin",
    "platform_notes"}


class Healthy(DoctorCase):
    def test_tc1_a_clean_install_at_a_tag_has_no_errors(self) -> None:
        code, report = self.doctor()
        self.assertEqual((code, report["errors"], report["warnings"]), (0, [], []))
        self.assertIn("on tag v0.4.0", self.messages(report, "info"))
        self.assertIn("Errors (0)", self.text().stdout)

    def test_tc6_it_writes_nothing(self) -> None:
        for repo in (self.forge, self.app):  # a stat change makes a plain `git status` rewrite the index
            os.utime(repo / "README.md", (1, 1))
        before = self.tree()
        self.doctor()
        self.text()
        self.assertEqual(self.tree(), before)

    def test_tc6b_gh_is_asked_only_for_a_token_it_must_not_refresh(self) -> None:
        self.doctor()
        self.assertEqual(set(self.gh_log.read_text(encoding="utf-8").splitlines()),
                         {"auth token --no-refresh telemetry=false"})

    def test_tc6c_the_real_gh_shim_leaves_no_bytecode(self) -> None:
        shims = self.tmp / "shims"
        shims.mkdir()
        (shims / "gh").symlink_to(self.code / "tools" / "gh" / "gh_shim")
        self.doctor(PATH=f"{shims}:{self.env['PATH']}")
        self.assertEqual(sorted(self.code.rglob("__pycache__")), [])


class Versions(DoctorCase):
    def test_tc2_an_unmet_min_version_names_the_upgrade(self) -> None:
        self.overlay(extra='min_version = "v0.5.0"\n')
        code, report = self.doctor()
        found = self.only(report, "errors", "min_version")
        self.assertEqual(code, 1)
        self.assertIn("v0.5.0", found["message"])
        self.assertIn("switch --detach v0.5.0  # or any newer release", found["fix"])

    def test_tc2b_on_main_with_no_tag_the_fix_is_a_pull(self) -> None:
        self.git("switch", "-q", "main", cwd=self.forge)
        self.git("tag", "-d", "v0.4.0", cwd=self.forge)
        self.overlay(extra='min_version = "v0.5.0"\n')
        fix = self.only(self.doctor()[1], "errors", "min_version")["fix"]
        self.assertTrue(fix.endswith("pull --ff-only --tags --depth=2147483647"), fix)  # a shallow clone has no tag
        self.assertNotIn("switch", fix)

    def test_a_met_min_version_is_quiet_and_compares_as_numbers(self) -> None:
        self.git("tag", "v0.10.0", cwd=self.forge)
        self.overlay(extra='min_version = "v0.9.0"\n')
        self.assertEqual(self.doctor()[1]["errors"], [])

    def test_tc8_past_the_tag_is_info_on_main_and_an_error_off_it(self) -> None:
        self.git("switch", "-q", "main", cwd=self.forge)
        self.commit(self.forge, "more")
        code, report = self.doctor()
        self.assertEqual((code, report["errors"]), (0, []))
        self.assertIn("main channel", self.messages(report, "info"))
        self.overlay(extra='min_version = "v0.4.0"\n')  # met by the tag behind HEAD
        self.assertEqual(self.doctor()[1]["errors"], [])
        self.git("switch", "-q", "--detach", cwd=self.forge)
        found = self.only(self.doctor()[1], "errors", "checkout_tag")
        self.assertRegex(found["message"], r"off its tag \(git describe: v0\.4\.0-1-g")
        self.assertIn("switch --detach v0.4.0", found["fix"])

    def test_tc8b_main_at_a_tag_is_still_main(self) -> None:
        self.git("switch", "-q", "main", cwd=self.forge)
        self.git("tag", "v0.5.0", cwd=self.forge_origin)
        self.overlay(extra='min_version = "v0.5.0"\n')
        report = self.doctor()[1]
        self.assertIn("main channel", self.messages(report, "info"))
        self.assertEqual(self.found(report, "newer_tag"), [])
        self.assertTrue(self.only(report, "errors", "min_version")["fix"].endswith("pull --ff-only --tags"))
        self.assertNotIn("switch", json.dumps(report))

    def test_a_newer_tag_is_a_warning_and_so_is_not_knowing(self) -> None:
        self.git("tag", "v0.10.0", cwd=self.forge_origin)  # newer as a number, older as text
        code, report = self.doctor()
        self.assertEqual(code, 0)
        self.assertIn("v0.10.0 is out", self.only(report, "warnings", "newer_tag")["message"])
        shutil.rmtree(self.forge_origin)
        code, report = self.doctor()
        self.assertEqual(code, 0)
        self.assertIn("cannot tell", self.only(report, "warnings", "newer_tag")["message"])


class Launchers(DoctorCase):
    def test_tc4_a_left_over_link_is_named_however_it_is_spelled(self) -> None:
        alias = self.tmp / "alias"
        alias.symlink_to(self.forge)
        for root in (self.forge, alias):
            with self.subTest(root=root.name):
                link = self.bin / "lane-old"
                link.unlink(missing_ok=True)
                link.symlink_to(root / "tools" / "lane" / "lane-old")
                code, report = self.doctor()
                found = self.only(report, "errors", "launchers")
                self.assertEqual((code, found["fix"]), (1, f"rm {link}"))
                self.assertIn(str(link), found["message"])
                self.assertIn(f"  fix: rm {link}\n", self.text().stdout)

    def test_tc4b_a_live_extra_link_is_no_finding(self) -> None:
        (self.bin / "lane3-provision").symlink_to(self.forge / "tools" / "lane" / "lane3-provision")
        (self.bin / "elsewhere").symlink_to(self.tmp / "gone")
        self.assertEqual(self.doctor()[1]["errors"], [])

    def test_tc12_the_verdict_is_the_installers(self) -> None:
        alias = self.tmp / "alias"
        alias.symlink_to(self.forge)
        other = self.tmp / "other"
        other.write_text("x", encoding="utf-8")
        target, src = self.bin / "lane2", self.forge / "tools" / "lane" / "lane2"
        cases = {"missing": lambda: None, "alias": lambda: target.symlink_to(alias / "tools/lane/lane2"),
                 "elsewhere": lambda: target.symlink_to(other), "real file": lambda: target.write_text("x")}
        for name, make in cases.items():
            with self.subTest(case=name):
                target.unlink(missing_ok=True)
                make()
                check, _was = foi._inspect_link(target, src, "lane2", force=False, dry_run=True)
                settled = check.status == foi.OK and "would link" not in check.detail
                rows = [f for f in self.found(self.doctor()[1], "launchers") if str(target) in f["message"]]
                self.assertEqual(bool(rows), not settled)
                for row in rows:
                    self.assertIn("--install", row["fix"])
                self.assertEqual(any("--force" in row["fix"] for row in rows), name == "elsewhere")

    def test_off_path_and_shadowed_are_errors(self) -> None:
        rest = self.env["PATH"].partition(":")[2]
        found = self.only(self.doctor(PATH=rest)[1], "errors", "launchers")
        self.assertTrue(found["fix"].startswith("export PATH="), found["fix"])
        early = self.stub("early", "lane2", "exit 0")
        found = self.only(self.doctor(PATH=f"{early}:{self.env['PATH']}")[1], "errors", "launchers")
        self.assertIn("shadows", found["message"])


class Machine(DoctorCase):
    def test_tc3_gh_not_logged_in_is_only_a_warning(self) -> None:
        self.stub("stubs", "gh", 'echo "not logged in" >&2; exit 1')
        code, report = self.doctor()
        self.assertEqual((code, report["exit"], report["errors"]), (0, 0, []))
        self.assertIn("not logged in", self.only(report, "warnings", "gh_login")["message"])

    def test_tc5_an_old_or_partial_python_is_an_error(self) -> None:
        for body, words in (("echo 3.10", ("3.10", "3.12")), ("echo 3.13; exit 1", ("tomllib",)),
                            ("exit 1", ("does not run",))):
            with self.subTest(body=body):
                early = self.stub("early", "python3", body)
                path = f"{early}:{self.env['PATH']}"
                code, report = self.doctor(PATH=path)
                self.assertEqual(code, 1)
                for word in words:
                    self.assertIn(word, self.only(report, "errors", "platform")["message"])
                code, report = self.doctor("--repo", ".", cwd=self.forge, PATH=path, MISE_TASK_NAME="doctor",
                                           MISE_ORIGINAL_CWD=str(self.app))
                self.assertEqual((code, report["errors"]), (0, []))
                self.assertIn("not checked", self.messages(report, "info"))

    def test_tc5b_doctors_own_python_is_checked_before_any_import(self) -> None:
        script = ("import sys, runpy; sys.modules['tomllib'] = None; sys.argv = ['doctor.py', '--json'];"
                  f"runpy.run_path({str(self.code / 'tools/onboard/doctor.py')!r}, run_name='__main__')")
        proc = subprocess.run([sys.executable, "-c", script], cwd=self.app, env=self.env, capture_output=True,
                              text=True, check=False)
        self.assertEqual((proc.returncode, proc.stderr), (1, ""))
        self.assertEqual([f["check"] for f in json.loads(proc.stdout)["errors"]], ["platform"])

    def test_own_version_timeout_and_macos(self) -> None:
        with unittest.mock.patch.object(doctor, "MIN_PYTHON", (99, 0)):
            self.assertEqual(doctor.own_interpreter().level, "error")
        ctx, real = unittest.mock.Mock(repo=self.app), shutil.which
        with unittest.mock.patch.object(forge_checks.shutil, "which",
                                        side_effect=lambda name: None if name == "timeout" else real(name)):
            self.assertIn(("error", "timeout is not on PATH"), [row[:2] for row in forge_checks.platform(ctx)])
        with unittest.mock.patch.object(forge_checks, "on_wsl", return_value=False), \
                unittest.mock.patch.object(forge_checks.sys, "platform", "darwin"):
            self.assertEqual([row[1] for row in forge_checks.platform_notes(ctx)], ["notes for macOS"])
        with unittest.mock.patch.object(forge_checks.shutil, "which", return_value=None):
            self.assertEqual([row[:2] for row in forge_checks.gh_login(ctx)], [("warning", "gh is not on PATH")])

    def test_the_first_file_parses_on_an_old_python(self) -> None:
        ast.parse((HERE / "doctor.py").read_text(encoding="utf-8"), feature_version=(3, 8))

    def test_old_shell_tools_are_errors(self) -> None:
        for name, body, word in (("bash", "printf 3.2", "bash is 3.2"), ("bash", "printf 4.3", "bash is 4.3"),
                                 ("readlink", "exit 1", "readlink -f")):
            with self.subTest(tool=name):
                early = self.stub(f"early-{name}", name, body)
                errors = self.found(self.doctor(PATH=f"{early}:{self.env['PATH']}")[1], "platform")
                self.assertTrue(any(word in f["message"] for f in errors), errors)


class Repo(DoctorCase):
    def test_tc9_a_key_in_the_wrong_file(self) -> None:
        self.overlay(extra='timezone = "UTC"\n')
        self.assertIn("instance setting", self.only(self.doctor()[1], "errors", "config")["message"])

    def test_config_that_does_not_load(self) -> None:
        for name, write, word in (
                ("projects.toml", lambda: self.manifest.write_text("[[project", encoding="utf-8"), "projects.toml"),
                ("instance.toml", lambda: self.instance("= broken\n"), "instance.toml"),
                ("overlay choice", lambda: self.instance("", overlay="sideways"), "lane_hook_overlay"),
                *((key, functools.partial(self.instance, f"{key} = 3\n"), f"`{key}`")
                  for key in ("lane3_policy", "codex_hook_paths", "projects_root", "forge_root", "timezone")),
                *((f"{path.name} not UTF-8", functools.partial(path.write_bytes, b"# caf\xe9\n"), f"{path.name}: "
                   if path != self.manifest else f"cannot read {path}")
                  for path in (self.manifest, self.conf / "harmonic-forge" / "instance.toml")),
                ("overlay", lambda: (self.app / ".claude/forge.toml").write_text("[pro", encoding="utf-8"),
                 "forge.toml"),
                ("unregistered", lambda: (self.register(lane_slots=None),
                                          (self.app / ".claude/forge.toml").unlink()), "no [[project]] entry for acme/app")):
            with self.subTest(case=name):
                self.write_configs()
                write()
                code, report = self.doctor()
                self.assertEqual(code, 1)
                self.assertIn(word, self.messages(report, "errors"))
                self.assertNotIn("could not run", self.messages(report, "errors"))

    def test_an_app_repo_that_is_no_checkout(self) -> None:
        code, report = self.doctor("--repo", str(self.tmp))
        self.assertEqual(code, 1)
        self.assertIn("not a git repository", self.only(report, "errors", "config")["message"])

    def test_git_refusing_the_app_repo_is_not_called_no_checkout(self) -> None:
        self.git("config", "--file", str(self.tmp / "gitconfig"), "safe.directory", str(self.forge), cwd=self.tmp)
        report = self.doctor(GIT_TEST_ASSUME_DIFFERENT_OWNER="1")[1]
        found = self.only(report, "errors", "config")
        self.assertIn("dubious ownership", found["message"])
        self.assertIn("safe.directory", found["message"])
        self.assertIn("do what git says", found["fix"])

    def test_a_bare_repo_with_worktrees(self) -> None:
        bare, tree = self.tmp / "layout" / ".bare", self.tmp / "layout" / "app"
        self.git("clone", "-q", "--bare", str(self.app), str(bare), cwd=self.tmp)
        self.git("remote", "set-url", "origin", "https://github.com/acme/app.git", cwd=bare)
        self.git("worktree", "add", "-q", "--detach", str(tree), cwd=bare)
        self.assertEqual(self.found(self.doctor(cwd=tree)[1], "config"), [])  # projects.toml registers it
        self.register(lane_slots=None)
        found = self.only(self.doctor(cwd=tree)[1], "errors", "config")
        self.assertIn("would refuse to launch", found["message"])
        self.assertIn("or a [[project]] entry in projects.toml", found["fix"])

    def test_tc10_lane_unset_inside_a_lane(self) -> None:
        found = self.only(self.doctor(cwd=self.lane2)[1], "errors", "lane_env")
        self.assertEqual(found["fix"], "start the session with lane2")
        self.assertEqual(self.found(self.doctor(cwd=self.lane2, LANE="2")[1], "lane_env"), [])
        self.assertEqual(self.doctor("--repo", str(self.lane2))[1]["errors"], [])  # the caller is not inside it

    def test_tc11_missing_worktree_dirty_checkout_and_a_check_that_raises(self) -> None:
        self.git("worktree", "remove", "--force", str(self.lane3), cwd=self.app)
        (self.forge / "README.md").write_text("edited\n", encoding="utf-8")
        (self.forge / "untracked").write_text("x", encoding="utf-8")
        cleanup = self.forge / "tools" / "lane" / "_lane_cleanup.sh"
        cleanup.unlink()
        code, report = self.doctor()
        self.assertEqual(code, 1)
        self.assertIn(f"--install --repo {self.app}", self.only(report, "errors", "worktrees")["fix"])
        dirty = self.only(report, "errors", "checkout_clean")["message"]
        self.assertIn("README.md", dirty)
        self.assertNotIn("untracked", dirty)
        self.assertIn("doctor could not run inhibitor", self.only(report, "errors", "inhibitor")["message"])

    def test_the_launchers_and_installers_refusals_are_errors(self) -> None:
        self.git("worktree", "remove", "--force", str(self.lane3), cwd=self.app)
        self.lane3.mkdir()
        (self.lane3 / "x").write_text("x", encoding="utf-8")
        self.manifest.write_text(self.manifest.read_text(encoding="utf-8").partition("[accounts.acme]")[0],
                                 encoding="utf-8")
        report = self.doctor()[1]
        self.assertIn("lane 1, 2, 3 would refuse to launch", self.only(report, "errors", "config")["message"])
        self.assertIn(str(self.lane3), self.only(report, "errors", "worktrees")["message"])
        self.git("remote", "remove", "origin", cwd=self.app)
        self.instance("lane3_policy = 3\n", overlay="sideways")
        report = self.doctor()[1]
        for word in ("`lane3_policy`", "`lane_hook_overlay`", "it has no origin remote"):
            self.assertIn(word, "\n".join(row["message"] for row in self.found(report, "config")))
        self.only(report, "errors", "worktrees")
        self.assertNotIn("could not run", json.dumps(report))
        (self.app / ".claude" / "forge.toml").unlink()  # and with nothing for the overlay reader to refuse
        report = self.doctor()[1]
        self.assertIn("would refuse to launch", "\n".join(row["message"] for row in self.found(report, "config")))
        self.assertNotIn("could not run", json.dumps(report))

    def test_an_app_registered_at_another_path_is_registered(self) -> None:
        """The launcher goes by origin."""
        (self.app / ".claude" / "forge.toml").unlink()
        self.register(lane_slots=True, path=self.tmp / "elsewhere")
        (self.slot("1") / "token").unlink()
        report = self.doctor()[1]
        self.assertEqual(self.found(report, "config"), [])
        self.assertIn("lane 1 has no gh token", self.only(report, "warnings", "lane_tokens")["message"])

    def test_a_home_inside_a_git_checkout_hides_nothing(self) -> None:
        self.git("init", "-q", cwd=self.home)
        (self.app / ".claude" / "forge.toml").write_text("[pro", encoding="utf-8")
        rows = "\n".join(row["message"] for row in self.found(self.doctor()[1], "config"))
        self.assertIn("outside any git checkout", rows)
        self.assertIn("forge.toml", rows)
        report = self.doctor(HARMONIC_FORGE_ROOT="")[1]
        self.assertIn("outside any git checkout", self.only(report, "errors", "forge_root")["message"])
        self.assertNotIn("could not run", json.dumps(report))

    def test_lane_tokens(self) -> None:
        for lane in "13":
            (self.slot(lane) / "token").unlink()
        code, report = self.doctor()
        rows = self.found(report, "lane_tokens")
        self.assertEqual((code, len(rows)), (0, 2), report["errors"])
        self.assertIn("lane 1 has no gh token", rows[0]["message"])
        self.assertIn("projects_token.py migrate acme-lane1", rows[0]["fix"])

    def test_a_token_only_in_hosts_yml_is_a_warning(self) -> None:
        """harmonic-forge#1577: the launcher refuses a lane whose hosts.yml holds the token."""
        (self.slot("2") / "token").unlink()
        (self.slot("2") / "hosts.yml").write_text(
            "github.com:\n    oauth_token: not-a-token\n    user: acme\n", encoding="utf-8")
        code, report = self.doctor()
        found = self.only(report, "warnings", "lane_tokens")
        self.assertEqual(code, 0, report["errors"])
        self.assertIn("lane 2's gh token is only in", found["message"])
        self.assertIn("projects_token.py migrate acme-lane2", found["fix"])
        self.assertNotIn("auth login", found["fix"])
        self.assertNotIn("not-a-token", json.dumps(report))
        (self.slot("2") / "token").write_text("\n", encoding="utf-8")  # an empty file is no token
        self.assertEqual(self.only(self.doctor()[1], "warnings", "lane_tokens"), found)

    def test_a_shared_token_only_in_hosts_yml_is_a_warning(self) -> None:
        self.register(lane_slots=False)
        slot = self.slot("1").parent / "acme"
        slot.mkdir(exist_ok=True)
        (slot / "token").unlink(missing_ok=True)
        (slot / "hosts.yml").write_text("github.com:\n    oauth_token: not-a-token\n", encoding="utf-8")
        _code, report = self.doctor()
        rows = self.found(report, "lane_tokens")
        self.assertEqual(len(rows), 2, rows)
        self.assertIn("lanes 1-3's gh token is only in", rows[0]["message"])
        self.assertTrue(rows[0]["fix"].endswith("projects_token.py migrate acme"), rows[0]["fix"])
        self.assertIn("share one gh login", rows[1]["message"])

    def test_lanes_on_one_login(self) -> None:
        for slots, start in ((False, "declare [accounts.acme]"), (None, "register acme/app in projects.toml")):
            with self.subTest(slots=slots):
                self.register(lane_slots=slots)
                code, report = self.doctor()
                found = self.only(report, "warnings", "lane_tokens")
                self.assertEqual(code, 0, report["errors"])
                self.assertIn("share one gh login", found["message"])
                self.assertTrue(found["fix"].startswith(start), found["fix"])


class WhereItStarts(DoctorCase):
    """The answer is about the install and the app, not about where `doctor` was started."""

    def healthy(self, *args: str, **env) -> None:
        code, report = self.doctor(*args, **env)
        self.assertEqual((code, report["errors"], report["warnings"]), (0, [], []))

    def test_from_a_per_issue_worktree(self) -> None:
        impl = self.tmp / ".worktrees" / "app-77-impl"
        self.git("worktree", "add", "-q", "--detach", str(impl), cwd=self.app)
        self.healthy(cwd=impl, LANE="2")

    def test_from_a_git_hook_or_alias(self) -> None:
        inside = self.git("rev-parse", "--absolute-git-dir", cwd=self.lane2).strip()
        self.healthy(cwd=self.lane2, LANE="2", GIT_DIR=inside, GIT_WORK_TREE=str(self.lane2),
                     GIT_INDEX_FILE=f"{inside}/index", GIT_OBJECT_DIRECTORY=str(self.app / ".git/objects"),
                     GIT_ALTERNATE_OBJECT_DIRECTORIES=str(self.app / ".git/objects"))

    def test_from_a_folder_that_was_deleted(self) -> None:
        gone = self.tmp / "gone"
        gone.mkdir()
        proc = subprocess.run(["sh", "-c", 'rmdir "$PWD" && exec "$@"', "sh", sys.executable,
                               str(self.code / "tools/onboard/doctor.py"), "--json", "--repo", str(self.app)],
                              cwd=gone, env=self.env, capture_output=True, text=True, check=False)
        self.assertEqual((proc.returncode, json.loads(proc.stdout or "{}").get("errors")), (0, []))
        gone.mkdir()
        proc = subprocess.run(["sh", "-c", 'rmdir "$PWD" && exec "$@"', "sh", sys.executable,
                               str(self.code / "tools/onboard/doctor.py"), "--json"],
                              cwd=gone, env=self.env, capture_output=True, text=True, check=False)
        self.assertEqual((proc.returncode, proc.stderr), (1, ""))
        self.assertIn("doctor could not start", self.only(json.loads(proc.stdout), "errors", "config")["message"])

    def test_python3_is_the_one_the_app_folder_gets(self) -> None:
        early = self.stub("early", "python3", f'''case "$(pwd)" in
"{self.app}") echo 3.10 ;;
*) exec "{sys.executable}" "$@" ;;
esac''')
        report = self.doctor("--repo", str(self.app), cwd=self.forge, PATH=f"{early}:{self.env['PATH']}")[1]
        self.assertIn("is 3.10", self.only(report, "errors", "platform")["message"])


class EveryCheck(DoctorCase):
    """TC7: each id surfaces from a fixture, with a fix, the same in both forms."""

    def test_tc7_every_check_reports(self) -> None:
        self.git("tag", "v0.5.0", cwd=self.forge_origin)
        self.commit(self.forge, "past the tag")
        (self.forge / "README.md").write_text("edited\n", encoding="utf-8")
        self.git("remote", "set-url", "origin", "https://github.com/acme/other.git", cwd=self.forge)
        (self.bin / "lane1").unlink()
        self.git("worktree", "remove", "--force", str(self.lane3), cwd=self.app)
        self.overlay(extra='min_version = "v0.9.0"\n')
        self.instance("lane3_policy = 3\n")
        self.register(lane_slots=False)
        self.stub("stubs", "gh", "exit 1")
        self.stub("stubs", "systemd-inhibit", "exit 1")
        early = self.stub("early", "python3", "echo 3.10")
        env = {"PATH": f"{early}:{self.env['PATH']}", "WSL_DISTRO_NAME": "scratch"}
        _code, report = self.doctor(cwd=self.lane2, **env)
        seen = {f["check"] for level in ("errors", "warnings", "info") for f in report[level]}
        # The last two need a root that fails and a drive mount: cases below.
        self.assertEqual(CHECK_IDS - seen - {"forge_root", "wsl_mount"}, set())
        self.assertNotIn("could not run", json.dumps(report))
        self.only(report, "warnings", "origin")
        self.only(report, "warnings", "inhibitor")
        self.assertEqual(self.only(report, "info", "platform_notes")["fix"],
                         f"https://github.com/{self.published()}/blob/main/README.md#quickstart")
        self.assertEqual(seen - CHECK_IDS, set())
        rows = [(level[:-1] if level != "info" else level, f) for level in ("errors", "warnings", "info")
                for f in report[level]]
        text = self.text(cwd=self.lane2, **env).stdout
        for level, row in rows:
            self.assertTrue(row["fix"].strip(), row)
            self.assertIn(f"{level}: {row['check']}: {' '.join(row['message'].split())}\n  fix: {row['fix']}\n", text)

    def test_a_forge_root_that_does_not_resolve_stands_alone(self) -> None:
        code, report = self.doctor(HARMONIC_FORGE_ROOT=str(self.tmp / "gone"))
        self.assertEqual(code, 1)
        self.assertIn("instance.toml", self.only(report, "errors", "forge_root")["fix"])
        self.assertNotIn("could not run", json.dumps(report))

    def test_a_check_that_raises_keeps_what_it_found_first(self) -> None:
        def check(_ctx):
            yield "warning", "found first", "fix it"
            raise SystemExit("then this")  # as manifest_identity does
        first, last = doctor.run_checks(unittest.mock.Mock(repo=Path("/an app")), [("config", (), check)])
        self.assertEqual((first.level, first.message), ("warning", "found first"))
        self.assertEqual((last.level, last.message), ("error", "doctor could not run config: SystemExit: then this"))
        self.assertIn("--repo '/an app'  # and file the traceback", last.fix)

    def test_a_forge_with_no_origin_and_a_staged_rename(self) -> None:
        self.git("remote", "remove", "origin", cwd=self.forge)
        self.git("mv", "README.md", "NEW.md", cwd=self.forge)
        report = self.doctor()[1]
        found = self.only(report, "warnings", "origin")
        self.assertIn("no origin remote", found["message"])
        for state in ("missing", "set"):  # the printed fix works from both
            subprocess.run(["sh", "-c", found["fix"]], env=self.env, check=True, capture_output=True)
            self.assertEqual(self.found(self.doctor()[1], "origin"), [], state)
        self.assertTrue(self.only(report, "errors", "checkout_clean")["message"].endswith(": NEW.md"))

    def test_a_windows_drive(self) -> None:
        ctx = forge_checks.Context.__new__(forge_checks.Context)
        ctx.root, ctx.repo_root = Path("/mnt/c/forge"), Path("/home/me/app")
        with unittest.mock.patch.object(forge_checks, "on_wsl", return_value=True):
            self.assertEqual([row[0] for row in forge_checks.wsl_mount(ctx)], ["warning"])

    def test_no_inhibitor(self) -> None:
        ctx = forge_checks.Context.__new__(forge_checks.Context)
        ctx.root = self.forge
        for count, levels in (("0", ["warning"]), ("6", [])):
            done = subprocess.CompletedProcess([], 0, count, "")
            with unittest.mock.patch.object(forge_checks, "run", return_value=done):
                self.assertEqual([row[0] for row in forge_checks.inhibitor(ctx)], levels)

    def test_the_installers_writers_are_never_named(self) -> None:
        for name in ("doctor.py", "doctor_forge_checks.py", "doctor_repo_checks.py"):
            source = (HERE / name).read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"_write_link|link_launchers|create_worktrees|_reach_origin_main|"
                                        r"foi\.install\(|mkdir|write_text", source), name)
            self.assertLess(len(source.splitlines()), 300, name)


if __name__ == "__main__":
    unittest.main()
