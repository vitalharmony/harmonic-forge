#!/usr/bin/env python3
"""Tests for the command lint, tools/precheck/lint.py (harmonic-forge#1292).

One class per rule, the level and parse-failure decisions, the layer set, the
hook wiring and the hook entry. Rule 1's parity tests carry every
unresolved-cwd assertion that moved here from
`tools/hooks/test_block_lane1_status_claims.py`, and Rule2 carries the cases
of the retired `tools/hooks/test_block_unbounded_poll.py`.
"""
from __future__ import annotations

import copy
import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tools" / "hooks"))

import lint  # noqa: E402
import replay_harness  # noqa: E402

ENV = frozenset({"HOME", "PATH", "PWD", "CLAUDE_JOB_DIR", "CLAUDE_PROJECT_DIR"})
SCRATCH = "/tmp/f1292/scratch"
MAIN = "/tmp/f1292/proj"
KILL_RUN = "python3 tools/gh/kill_check.py run --issue 1 --checks c.json"
L1_POST = "python3 tools/gh/l1_post.py --kind handoff --repo o/r --issue 1 --file /tmp/x.md"


def refuses(command: str, env=ENV) -> str | None:
    return lint.refuses(command, None, env)


def fill(command: str) -> str:
    return command.replace("{SCRATCH}", SCRATCH).replace("{MAIN}", MAIN)


class Base(unittest.TestCase):
    """Every test runs with its own precheck store, so `decide` never writes
    the operator's real `lint.jsonl`."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name)
        patcher = mock.patch.dict(os.environ, {"PRECHECK_GATE_DIR": str(self.store)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def assertRule(self, n: int, command: str, env=ENV) -> str:
        reason = refuses(command, env)
        self.assertIsNotNone(reason, command)
        self.assertTrue(reason.startswith(f"precheck lint (harmonic-forge#1292) rule {n}:"), reason)
        return reason

    def assertAllows(self, command: str, env=ENV) -> None:
        self.assertIsNone(refuses(command, env), command)

    def rows(self) -> list[dict]:
        path = self.store / lint.LOG_NAME
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


# --------------------------------------------------------------------------
# Rule 1: write targets.

class Rule1(Base):
    def test_unassigned_variable_target_refuses(self):
        reason = self.assertRule(1, 'echo x > "$undefined_dir/f"')
        self.assertIn("$undefined_dir", reason)
        self.assertRule(1, "rm -rf $nowhere/build")
        self.assertRule(1, "mv a.txt ${dest}/a.txt")
        self.assertRule(1, "echo x | tee $out/log")

    def test_env_and_same_string_names_allow(self):
        self.assertAllows('d=/tmp/x; echo y > "$d/f"')
        self.assertAllows("echo y > $HOME/f", frozenset({"HOME"}))
        self.assertAllows('export o=/tmp/o && echo y >> "${o}/f"')
        self.assertAllows("for f in /tmp/a /tmp/b; do echo y > $f; done")
        self.assertAllows("read name; echo y > /tmp/$name")
        self.assertAllows('echo y > "${TMPDIR:-/tmp}/x.log"')
        self.assertAllows('out=$(mktemp); echo y > "$out"')

    def test_an_env_name_resolves_only_from_env_names(self):
        self.assertRule(1, "echo y > $HOME/f", frozenset())

    def test_reads_and_literal_targets_allow(self):
        self.assertAllows("grep -rn foo $somewhere")
        self.assertAllows("echo x > /tmp/f1292/out.txt")
        self.assertAllows("ls > /dev/null 2>&1")
        self.assertAllows("rm -f /tmp/f1292/x")


class Rule1Parity(Base):
    """The retired unresolved-cwd guard of block_lane1_status_claims.py
    (harmonic-forge#529, #1116, #1262), kept in meaning. Every assertion here
    moved from tools/hooks/test_block_lane1_status_claims.py."""

    def assertUnresolved(self, command: str, variable: str | None = None) -> str:
        reason = self.assertRule(1, fill(command))
        self.assertIn("cannot resolve statically", reason)
        if variable is not None:
            self.assertIn(f"`${variable}`", reason)
            self.assertIn("Pass an absolute path for the write target", reason)
        return reason

    def corpus(self) -> list[dict]:
        fixture = ROOT / "tools" / "hooks" / "fixtures" / "f1116_cwd_corpus.json"
        return json.loads(fixture.read_text(encoding="utf-8"))["rows"]

    def test_f1116_corpus_deny_unresolved_rows(self):
        rows = self.corpus()
        self.assertEqual(len(rows), 68)
        unresolved = [row for row in rows if row["expect"] == "deny-unresolved"]
        self.assertEqual(len(unresolved), 36)
        for row in unresolved:
            with self.subTest(command=row["command"]):
                self.assertUnresolved(row["command"])

    def test_f1116_corpus_resolving_rows_are_not_unresolved(self):
        """AC5's count: 32 of 68 resolve (ceiling 60)."""
        resolved = 0
        for row in self.corpus():
            reason = refuses(fill(row["command"])) or ""
            if "cannot resolve statically" not in reason:
                resolved += 1
                self.assertNotEqual(row["expect"], "deny-unresolved", row["command"])
        self.assertEqual(resolved, 32)

    def test_assigned_cd_variable_still_unresolved(self):
        self.assertUnresolved("w=/x; cd $w; echo x > tracked.md", "w")

    def test_interpreter_write_after_unresolved_cd_refuses(self):
        self.assertUnresolved("cd \"$D\" && python3 -c \"open('out.txt','w').write('x')\"")
        self.assertUnresolved("cd \"$D\" && python3 <<'PY'\nopen('out.txt', 'w').write('x')\nPY")

    def test_f529_shapes(self):
        self.assertUnresolved('cd "$D" && cat > out.txt')
        self.assertUnresolved('for d in /tmp/a /tmp/b; do cd "$d" && cat > out.txt; done')
        # The nested script is one token to the outer pass.
        self.assertUnresolved('bash -c "cd /tmp/x && cat > out.txt"')

    def test_f529_negatives(self):
        self.assertAllows('for d in /tmp/a /tmp/b; do cd "$d" && echo x > /tmp/out.txt; done')
        self.assertAllows('for d in /tmp/a; do cd "$d" && ls > /dev/null; done')
        self.assertAllows('D=/tmp/x; cd "$D" && grep -rn foo .')
        self.assertAllows("pushd /tmp/x && cat > out.txt")
        self.assertAllows("cd -P /tmp/x && cat > out.txt")

    def test_f1116_every_other_shape_stays_unresolved(self):
        for command in (
            # not one flat && / ; chain
            "w={SCRATCH}\ncd $w && echo > f",
            "w={SCRATCH}; cd $w || echo > f",
            "w={SCRATCH}; cd $w && echo x | tee f",
            "w={SCRATCH}; cd $w && echo x > f &",
            "w={SCRATCH}; cd $w && echo x > f 2>&1",
            "w={SCRATCH}; cd $w && (echo x > f)",
            "w={SCRATCH}; cd $w && { echo x > f; }",
            "if true; then w={SCRATCH}; fi; cd $w && echo > f",
            "w={SCRATCH}; cd $w && echo $(date) > f",
            "w={SCRATCH}; cd $w && echo `date` > f",
            "w={SCRATCH}; cd $w && cat <(true) > f",
            "w={SCRATCH}; cd $w && cat <<EOF > f",
            "w={SCRATCH}; cd $w && echo x \\\n > f",
            # something other than an assignment before the cd
            "mkdir -p {SCRATCH}; w={SCRATCH}; cd $w && echo > f",
            "w={SCRATCH}; true; cd $w && echo > f",
            "w={SCRATCH} true; cd $w && echo > f",
            # canonical alphabet: `"` only as a whole `"$name"` token
            'export w="{SCRATCH}" && cd "${w}" && echo x > f',
            'w="{SCRATCH}"; cd $w && echo > f',
            'w={SCRATCH}; cd "$w/sub" && echo > f',
            "w={SCRATCH};\tcd $w && echo > f",
            "export\tw={SCRATCH}; cd $w && echo > f",
            "w={SCRATCH}; cd $w && echo x>f",
            "w={SCRATCH}>x; cd $w && echo > f",
            "w={SCRATCH}; cd $w > f && echo > f",
            # name and value rules
            "PWD={SCRATCH}; cd $PWD && echo > f",
            "w={SCRATCH}; w={SCRATCH}; cd $w && echo > f",
            "w=.; cd $w && echo > f",
            "w=rel/dir; cd $w && echo > f",
            "w='{SCRATCH}'; cd $w && echo > f",
            'w="~/scratch"; cd $w && echo > f',
            "w={SCRATCH}/*; cd $w && echo > f",
            "w=$x/sub; cd $w && echo > f",
            "w=$(pwd); cd $w && echo > f",
            # operand rules
            "w={SCRATCH}; cd '$w' && echo > f",
            "w={SCRATCH}; cd $w* && echo > f",
            "w={SCRATCH}; cd -P $w && echo > f",
            # exactly one directory change, && after it
            "w={SCRATCH}; cd $w; echo > f",
            "w={SCRATCH}; cd $w && echo > f; echo > g",
            "w={SCRATCH}; cd $w && cd sub && echo > f",
            "w={SCRATCH}; pushd $w && echo > f",
            "w={SCRATCH}; cd $w && popd && echo > f",
            # NAME appears nowhere else
            "w={SCRATCH}; cd $w && w={MAIN} && echo > f",
            "w={SCRATCH}; cd $w && echo w > f",
        ):
            with self.subTest(command=command):
                self.assertUnresolved(command)

    def test_f1116_mktemp_stays_unresolved(self):
        for command in ("t=$(mktemp -d); cd $t && echo > f", 't="$(mktemp -d)"; cd "$t" && echo > f',
                        "t=$(mktemp -d -t x.XXXX) && cd $t && echo > f"):
            with self.subTest(command=command):
                self.assertUnresolved(command, "t")

    def test_f1116_ac4_names_the_variable(self):
        self.assertUnresolved("cd $W && echo > f", "W")
        self.assertUnresolved('cd "${W}/sub" && echo > f', "W")
        self.assertUnresolved("W={SCRATCH}; cd $W; echo > f", "W")
        reason = self.assertUnresolved("cd $W && echo > f")
        self.assertIn("Pass an absolute path for the write target", reason)
        self.assertIn("harmonic-forge#529", reason)

    def test_f1116_attack_shapes(self):
        for command in (
            'wx={SCRATCH}; declare w""x={MAIN}; cd $wx && echo x > README.md',
            'wx={SCRATCH}; read w""x; cd $wx && echo x > README.md',
            "w={SCRATCH}; cd $w && cd - && echo x > tracked.md",
            "w={SCRATCH}; declare -n n=$(printf '\\x77'); n={MAIN}; cd $w && echo x > README.md",
            "w={SCRATCH}; (cd $w); echo x > README.md",
            "w={SCRATCH}; cd $w | cat; echo x > README.md",
            "DIRSTACK=/var/tmp; cd $DIRSTACK && echo x > CLAUDE.md",
            "FUNCNAME=/tmp/zz && cd $FUNCNAME && echo x > README.md",
            "PPID=/tmp; cd $PPID && echo x > README.md",
            "W=/tmp; cd $W && echo x > README.md",
            "export\fw={SCRATCH}; cd $w && echo x > README.md",
            "export\vw={SCRATCH}; cd $w && echo x > README.md",
            "export\tw={SCRATCH}; cd $w && echo x > README.md",
            "w={SCRATCH}; cd $w && echo x > `printf {MAIN}/tracked.md`",
            "w={SCRATCH}; cd $w && echo x > $HOME/proj/tracked.md",
        ):
            with self.subTest(command=command):
                self.assertRule(1, fill(command))

    def test_f1262_alias_sequence_and_denial_text(self):
        self.assertUnresolved("dest={SCRATCH}\nshopt -s expand_aliases\nalias q=source\nq /tmp/evil.sh\n"
                              "cd $dest\necho hi > $dest/backend/x.py")
        reason = self.assertUnresolved("s=/tmp/zz; cd $s/sub; echo hi > $s/out.py", "s")
        self.assertIn("The variable `$s` could not be resolved. ", reason)
        self.assertNotIn("assign it to a literal", reason)
        self.assertIn("The rule that failed", reason)
        self.assertIn("a write target must be absolute", reason)


# --------------------------------------------------------------------------
# Rule 2: an unbounded poll (the retired block_unbounded_poll.py's cases).

class Rule2(Base):
    def test_until_grep_sleep_refuses(self):
        reason = self.assertRule(2, 'until grep -q "^exit=" out.log; do sleep 10; done')
        self.assertIn("timeout 1800", reason)
        self.assertIn("background", reason)

    def test_for_loop_with_sleep_refuses(self):
        self.assertRule(2, "for i in 1 2 3; do sleep 5; done")

    def test_retired_hook_denials_hold(self):
        for command in (
            "while pgrep -f job >/dev/null\ndo\n  sleep 15\ndone; echo ok",
            "until false; do sleep 1; done; timeout 5 true",
            "timeout 5 true; until false; do sleep 1; done",
            "curl --connect-timeout 5 x; until false; do sleep 1; done",
            "until a; do until b; do :; done; sleep 5; done",
            "while sleep 10; do grep -q x f && break; done",
            "bash -c 'until x; do sleep 1; done'",
            "if true; then while :; do sleep 1; done; fi",
            "{ until x; do sleep 1; done; }",
            "if a; then :; else until b; do sleep 1; done; fi",
            "if a; then :; elif b; then while :; do sleep 1; done; fi",
            "! until x; do sleep 1; done",
            "until x; do exec sleep 1; done",
            "until [ -f x ]; do /bin/sleep 5; done",
            "until x; do command sleep 1; done",
            "bash -lc 'until x; do sleep 1; done'",
            'bash -x -c "until f; do sleep 1; done"',
            "zsh -c 'until f; do sleep 1; done'",
            "dash -c 'while :; do sleep 1; done'",
            "bash -cx 'until f; do sleep 10; done'",
            "bash -c -x 'until f; do sleep 10; done'",
        ):
            with self.subTest(command=command):
                self.assertRule(2, command)

    def test_retired_hook_allows_hold(self):
        for command in ("timeout 600 bash -c 'until grep -q x f; do sleep 10; done'",
                        "ls | while read f; do echo $f; done", "sleep 5",
                        'git commit -m "wait until ready; do not sleep forever; done"',
                        "bash -x script.sh"):
            with self.subTest(command=command):
                self.assertAllows(command)

    def test_large_input_is_decided_quickly(self):
        start = time.monotonic()
        refuses("while x; do " * 3000)
        self.assertLess(time.monotonic() - start, 2)


# --------------------------------------------------------------------------
# Rule 3: substitution in a double-quoted or unquoted argument.

class Rule3(Base):
    def test_double_quoted_backtick_in_gh_issue_comment_body_refuses(self):
        reason = self.assertRule(3, 'gh issue comment 1 --repo o/r --body "see `ls` output"')
        self.assertIn("--body-file", reason)

    def test_commit_dollar_paren_refuses(self):
        reason = self.assertRule(3, 'git commit -m "release $(date +%Y)"')
        self.assertIn("git commit -F <file>", reason)
        self.assertRule(3, 'git commit -m "docs: adds `mise run hygiene` to the task list"')

    def test_single_quoted_backtick_allows(self):
        self.assertAllows("gh issue comment 1 --repo o/r --body 'see `ls` output'")
        self.assertAllows("git commit -m 'adds `x` to y'")

    def test_heredoc_commit_allows(self):
        self.assertAllows("git commit -F - <<'EOF'\nsubject\n\nbody with `backticks`\nEOF")

    def test_a_read_call_with_substitution_allows(self):
        self.assertAllows('echo "today is $(date)"')
        self.assertAllows('gh api "repos/o/r/issues/$(cat n)"')

    def test_loop_newline_and_substitution_in_one_string(self):
        base = 'x=$(date)\nfor f in a b; do gh issue comment 1 --repo o/r --body "see $(cat f)"; done'
        self.assertRule(3, base)
        self.assertRule(2, base.replace("for f in a b;", "while true; do sleep 5; done\nfor f in a b;"))
        # The lexer's segments and simple_commands' differ in count here (a
        # `done` segment, a heredoc body, a `$( )` group): never paired by index.
        self.assertRule(3, 'for f in a; do echo; done\ngh issue comment 1 --repo o/r --body "see $(cat f)"')
        self.assertRule(3, "cat <<'EOF'\nbody\nEOF\ngh issue comment 1 --repo o/r --body \"see `ls`\"")

    def test_an_escaped_quote_does_not_hide_a_substitution(self):
        """Preclose pass 1 S4: `\\"` inside the double-quoted argument."""
        self.assertRule(3, 'git commit -m "fix \\"foo\\" then $(date)"')
        self.assertRule(3, 'git commit -m "fix \\"foo\\" then `date`"')
        self.assertRule(3, 'gh issue comment 1 --repo o/r --body "the \\"x\\" flag: $(cat f)"')
        # An escaped `$`/backtick is literal; an escaped backslash is not an escape of `$(`.
        self.assertAllows('git commit -m "costs \\$(none) and \\`none\\`"')
        self.assertRule(3, 'git commit -m "a \\\\$(date)"')

    def test_a_glued_flag_value_is_read(self):
        """Preclose pass 1 S5: `--message="…"` / `--body="…"`."""
        self.assertRule(3, 'git commit --message="$(date) x"')
        self.assertRule(3, 'gh pr create --title t --body="$(cat f) x"')
        self.assertAllows("gh pr create --title t --body='$(cat f) x'")

    def test_an_unquoted_substitution_in_a_publish_argument_refuses(self):
        """Operator ruling Q7 (preclose pass 1 S12): bash runs an unquoted
        backtick or `$( )` as readily as a double-quoted one."""
        reason = self.assertRule(3, "git commit -m `whoami`")
        self.assertIn("git commit -F <file>", reason)
        self.assertRule(3, "git commit -m $(date)")
        self.assertRule(3, "git commit -m x$(date)y")
        self.assertRule(3, 'git commit -m "fix "$(whoami)')
        self.assertRule(3, "git commit --message=`whoami`")
        reason = self.assertRule(3, "gh issue comment 1 --repo o/r --body `cat f`")
        self.assertIn("--body-file", reason)
        self.assertRule(3, "gh pr create --title t --body $(cat f)")
        self.assertRule(3, "gh pr create --title=$(cat t) --body x")

    def test_a_literal_or_escaped_unquoted_marker_allows(self):
        """Q7 keeps single-quoted text and an escaped `\\$(`/`` \\` `` literal."""
        self.assertAllows("git commit -m 'a $(b) and `c`'")
        self.assertAllows("gh pr create --title t --body='see `ls` x'")
        self.assertAllows("git commit -m \\$(date)")
        self.assertAllows("git commit -m \\`whoami\\`")
        self.assertAllows("x=$(date); git commit -m done")
        self.assertAllows("echo $(date) && gh issue comment 1 --repo o/r --body-file f")
        self.assertAllows("git commit -m $((1+2))")


# --------------------------------------------------------------------------
# Rule 4: a multi-line git commit -m.

class Rule4(Base):
    def test_multiline_commit_m_refuses(self):
        for command in ('git commit -m "subject\n\nbody"', 'git -C d commit -q -m "a\nb"',
                        'git commit -am "a\nb"', 'git commit --message="a\nb"', "git commit -m'a\nb'"):
            with self.subTest(command=command):
                self.assertIn("git commit -F <file>", self.assertRule(4, command))

    def test_one_line_and_file_messages_allow(self):
        self.assertAllows('git commit -m "fix: correct the off-by-one in board_sync"')
        self.assertAllows("git commit -F /tmp/msg.txt")
        self.assertAllows('git log -m "a\nb"')


# --------------------------------------------------------------------------
# Rule 5: a gated tool piped into tail/head.

class Rule5(Base):
    def test_kill_check_run_piped_to_tail_refuses(self):
        self.assertRule(5, KILL_RUN + " | tail -5")
        self.assertRule(5, KILL_RUN + " 2>&1 | head -20")

    def test_read_piped_to_tail_allows(self):
        self.assertAllows("git log --oneline | tail -5")
        # Preclose pass 1 S11: the string is publish-level, so rule 5 runs and only
        # its per-step floor lets the local-write --validate form through.
        command = KILL_RUN + " --validate | tail -5 | gh issue comment 1 --repo o/r --body-file -"
        self.assertGreaterEqual(lint.effects.RANK[lint.string_level(command)], lint.FLOOR)
        self.assertAllows(command)

    def test_gh_run_view_piped_to_tail_allows(self):
        self.assertAllows("gh run view 1 --log-failed --repo o/r | tail -50")


# --------------------------------------------------------------------------
# Rule 6: two state-changing steps chained.

class Rule6(Base):
    def test_scratch_write_and_l1_post_chained_refuses(self):
        self.assertRule(6, "echo body > /tmp/x.md && " + L1_POST)
        self.assertRule(6, "cat <<'EOF' > /tmp/x.md\nbody\nEOF\n" + L1_POST)

    def test_two_reads_chained_allows(self):
        self.assertAllows("git status && git log --oneline -3")
        self.assertAllows("ls /tmp; " + L1_POST + " --dry-run")
        # Preclose pass 1 S9: above the floor, a read chained to one publish is
        # one state-changing step, so rule 6 runs and the read must not count.
        command = "git status && " + L1_POST
        self.assertGreaterEqual(lint.effects.RANK[lint.string_level(command)], lint.FLOOR)
        self.assertAllows(command)

    def test_a_pipeline_is_one_step(self):
        self.assertAllows(L1_POST + " | tee /tmp/post.log")
        # Preclose pass 1 S8: two state-changing members (a shared-state run and
        # a file write) in one pipeline are one step.
        command = KILL_RUN + " 2>&1 | grep -v DEBUG > /tmp/kc.log"
        self.assertGreaterEqual(lint.effects.RANK[lint.string_level(command)], lint.FLOOR)
        self.assertAllows(command)


# --------------------------------------------------------------------------
# Rule 7: a timeout below the mode's expected duration.

class Rule7(Base):
    """Every test reads a patched in-test registry, never the live effects.toml."""

    def setUp(self) -> None:
        super().setUp()
        import effects  # noqa: PLC0415
        registry = copy.deepcopy(effects.load(check_examples=False))
        for path, name, seconds in (("tools/gh/kill_check.py", "run", 1980),
                                    ("tools/gh/l1_post.py", "post (every --kind)", 300)):
            tool = next(t for t in registry["tools"] if t["path"] == path)
            next(m for m in tool["modes"] if m["name"] == name)["duration_s"] = seconds
        patcher = mock.patch.object(lint, "_registry", return_value=registry)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_kill_check_run_under_timeout_1700_refuses(self):
        reason = self.assertRule(7, "timeout 1700 " + KILL_RUN)
        self.assertIn("1700", reason)
        self.assertIn("1980", reason)
        self.assertIn("timeout <N>", reason)

    def test_l1_post_under_timeout_110_refuses(self):
        self.assertIn("300", self.assertRule(7, "timeout 110 " + L1_POST))
        self.assertRule(7, "timeout 110 mise run l1-post --kind handoff --repo o/r --issue 1 --file f.md")

    def test_timeout_kill_after_option_consumes_its_value(self):
        for command in ("timeout -k 5 1700 " + KILL_RUN, "timeout -s KILL 1700 " + KILL_RUN,
                        "timeout --kill-after 5 1700 " + KILL_RUN):
            with self.subTest(command=command):
                reason = self.assertRule(7, command)
                self.assertIn("timeout 1700", reason)
                self.assertNotIn("timeout 5 ", reason)

    def test_timeout_minute_suffix(self):
        self.assertIn("timeout 1800", self.assertRule(7, "timeout 30m " + KILL_RUN))

    def test_precheck_form_under_short_timeout_allows(self):
        self.assertAllows("timeout 60 " + KILL_RUN + " --validate")
        # Preclose pass 1 S10: piped into a publish, the string is above the
        # floor, so rule 7 runs and only the precheck form keeps it allowed.
        command = "timeout 60 " + KILL_RUN + " --validate | gh issue comment 1 --repo o/r --body-file -"
        self.assertGreaterEqual(lint.effects.RANK[lint.string_level(command)], lint.FLOOR)
        self.assertAllows(command)

    def test_long_enough_or_disabled_timeouts_allow(self):
        self.assertAllows("timeout 2000 " + KILL_RUN)
        self.assertAllows("timeout 1h " + KILL_RUN)
        self.assertAllows("timeout 0 " + KILL_RUN)

    def test_an_unreadable_duration_is_a_parse_failure(self):
        verdict = lint.evaluate("timeout soon " + KILL_RUN, None, ENV)
        self.assertIsNone(verdict.refusal)
        self.assertIn(7, verdict.skipped)


# --------------------------------------------------------------------------
# Decision 1: levels.

class Levels(Base):
    def test_destructive_rules_refuse_on_an_ungated_command(self):
        self.assertEqual(lint.string_level('echo x > "$nowhere/f"'), "read")
        self.assertRule(1, 'echo x > "$nowhere/f"')
        self.assertEqual(lint.string_level('git commit -m "a\nb"'), "read")
        self.assertRule(4, 'git commit -m "a\nb"')

    def test_rule6_on_two_local_writes_allows(self):
        self.assertAllows("echo a > /tmp/a && echo b > /tmp/b")
        self.assertAllows("mkdir -p /tmp/d; touch /tmp/d/x")

    def test_path_naming_a_family_is_not_a_family(self):
        for command in ("cd /x/tools/gh && ls", "ls tools/gh | head"):
            with self.subTest(command=command):
                self.assertEqual(lint.string_level(command), "read")
                self.assertAllows(command)
        self.assertAllows("cd /x/tools/gh && echo a > /tmp/a && echo b > /tmp/b")

    def test_the_level_of_registered_and_outside_calls(self):
        self.assertEqual(lint.string_level(KILL_RUN), "shared-state")
        self.assertEqual(lint.string_level(KILL_RUN + " --validate"), "local-write")
        self.assertEqual(lint.string_level(L1_POST), "external-publish")
        self.assertEqual(lint.string_level("gh issue comment 1 --body x"), "external-publish")
        self.assertEqual(lint.string_level("bash -c 'gh issue comment 1 --body x'"), "external-publish")


# --------------------------------------------------------------------------
# Decision 5: parse failure is allowed and logged.

class Parse(Base):
    def test_unbalanced_quote_allows(self):
        self.assertAllows('echo "unbalanced > $x/f')
        self.assertAllows('git commit -m "a\nb')

    def test_parse_failure_is_logged_without_command_text(self):
        command = 'echo "uniquelintmark > $x/f'
        self.assertIsNone(lint.decide({"tool_name": "Bash", "tool_input": {"command": command},
                                       "session_id": "s1"}))
        rows = self.rows()
        self.assertEqual([r["outcome"] for r in rows], ["lint-parse-failure"])
        self.assertTrue(rows[0]["fp"])
        self.assertIn("rule1", rows[0]["tool"])
        text = (self.store / lint.LOG_NAME).read_text(encoding="utf-8")
        self.assertNotIn("uniquelintmark", text)
        self.assertNotIn("echo", text)

    def test_a_refusal_is_logged_without_command_text(self):
        reason = lint.decide({"tool_name": "Bash", "tool_input": {"command": 'git commit -m "uniq\nmark"'}})
        self.assertIn("rule 4", reason)
        rows = self.rows()
        self.assertEqual([(r["outcome"], r["tool"]) for r in rows], [("lint-refused", "rule4-multiline-commit")])
        self.assertNotIn("uniq", (self.store / lint.LOG_NAME).read_text(encoding="utf-8"))

    def test_rules_1_and_2_survive_a_rule3_lexer_failure(self):
        row = next(r for r in Rule1Parity().corpus() if r["expect"] == "deny-unresolved")
        with mock.patch.object(lint, "rule3_tokens", side_effect=ValueError("boom")):
            poll = lint.decide({"tool_name": "Bash", "tool_input": {
                "command": 'until grep -q "^exit=" out.log; do sleep 10; done'}})
            cwd = lint.decide({"tool_name": "Bash", "tool_input": {"command": fill(row["command"])}})
        self.assertIn("rule 2:", poll or "")
        self.assertIn("rule 1:", cwd or "")
        failures = [r for r in self.rows() if r["outcome"] == "lint-parse-failure"]
        self.assertEqual(len(failures), 2)
        self.assertTrue(all(r["tool"] == "rule3" for r in failures))

    def test_a_registry_error_keeps_rules_1_and_2_and_is_logged(self):
        """Preclose pass 1 S3: an effect registry that fails validation skips
        rules 3 to 7 only; rules 1 and 2 still refuse, and a row names the error."""
        fault = lint.effects.RegistryError("tools/registry/effects.toml: duration_s must be an int")
        with mock.patch.object(lint, "_registry", side_effect=fault):
            poll = lint.decide({"tool_name": "Bash", "tool_input": {"command": "while true; do sleep 5; done"}})
            target = lint.decide({"tool_name": "Bash", "tool_input": {"command": 'rm -rf "$UNSETX/build"'}})
        self.assertIn("rule 2:", poll or "")
        self.assertIn("rule 1:", target or "")
        errors = [r for r in self.rows() if r["outcome"] == "lint-error"]
        self.assertEqual(len(errors), 2)
        for row in errors:
            self.assertEqual(row["tool"], "rule3,rule4,rule5,rule6,rule7")
            self.assertIn("RegistryError", row["reason"])
            self.assertIn("duration_s", row["reason"])
        self.assertEqual([r["outcome"] for r in self.rows() if r["outcome"] == "lint-refused"],
                         ["lint-refused", "lint-refused"])

    def test_a_fault_in_rule3s_classify_keeps_rule_2_and_is_logged(self):
        with mock.patch.object(lint, "rule3", side_effect=KeyError("x")):
            poll = lint.decide({"tool_name": "Bash", "tool_input": {"command": "while true; do sleep 5; done"}})
        self.assertIn("rule 2:", poll or "")
        self.assertEqual([(r["outcome"], r["tool"], r["reason"]) for r in self.rows()
                          if r["outcome"] == "lint-error"], [("lint-error", "rule3", "KeyError")])


# --------------------------------------------------------------------------
# The layer set, the wiring and the hook.

class LayerSet(unittest.TestCase):
    def test_registry_v1_lint_layer_names_lint_py(self):
        for name in ("design-v1.json", "registry-v1.json"):
            with self.subTest(layer_set=name):
                data = json.loads((HERE / "layersets" / name).read_text(encoding="utf-8"))
                layer = next(layer for layer in data["layers"] if layer["name"] == "lint")
                self.assertEqual(layer["module"], "../lint.py")
        module = replay_harness.load_module(HERE / "lint.py")
        self.assertIsNone(module.refuses("ls", None, replay_harness.HARNESS_ENV_NAMES))
        self.assertIsNotNone(module.refuses('git commit -m "a\nb"', None, replay_harness.HARNESS_ENV_NAMES))


class Wiring(unittest.TestCase):
    def test_settings_and_lane_hookset_wire_it_alike(self):
        def commands(path):
            data = json.loads(path.read_text(encoding="utf-8"))
            return [(h["command"], h.get("timeout"), h.get("onFailure"))
                    for block in data["hooks"]["PreToolUse"] if block.get("matcher") == "Bash"
                    for h in block["hooks"] if "precheck_lint.py" in h["command"]]
        lane = [(c.replace("@FORGE_ROOT@", "${HOME}/harmonic-forge"), t, f)
                for c, t, f in commands(ROOT / "tools" / "lane" / "lane_hooks.json")]
        project = commands(ROOT / ".claude" / "settings.json")
        self.assertEqual(len(lane), 1)
        self.assertEqual(lane, project)
        self.assertEqual(project[0][1:], (10, "block"))

    def test_the_retired_poll_hook_is_unwired(self):
        """Preclose pass 1 S1/S2: the script stays as an exit-0 no-op for HRSE2's
        unguarded callers (tools/hooks/test_block_unbounded_poll.py pins it), and
        forge wires it nowhere."""
        for path in (ROOT / ".claude" / "settings.json", ROOT / "tools" / "lane" / "lane_hooks.json"):
            self.assertNotIn("block_unbounded_poll", path.read_text(encoding="utf-8"))


class Hook(Base):
    def test_harness_env_names_resolve_without_os_environ(self):
        environ = {k: v for k, v in os.environ.items() if k != "CLAUDE_JOB_DIR"}
        with mock.patch.dict(os.environ, environ, clear=True):
            self.assertIsNone(lint.decide({"tool_name": "Bash",
                                           "tool_input": {"command": 'echo x > "$CLAUDE_JOB_DIR/x"'}}))

    def test_a_live_env_name_resolves(self):
        with mock.patch.dict(os.environ, {"F1292_LIVE_DIR": "/tmp"}):
            self.assertIsNone(lint.decide({"tool_name": "Bash",
                                           "tool_input": {"command": 'echo x > "$F1292_LIVE_DIR/x"'}}))

    def test_other_tools_and_empty_commands_are_not_decided(self):
        self.assertIsNone(lint.decide({"tool_name": "Read", "tool_input": {"command": 'git commit -m "a\nb"'}}))
        self.assertIsNone(lint.decide({"tool_name": "Bash", "tool_input": {"command": "  "}}))
        self.assertIsNone(lint.decide([]))

    def test_the_hook_script_prints_a_deny(self):
        sys.path.insert(0, str(ROOT / "tools" / "hooks"))
        import precheck_lint  # noqa: PLC0415
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": 'git commit -m "a\nb"'}})
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload.encode()))), \
             redirect_stdout(out):
            self.assertEqual(precheck_lint.main(), 0)
        decision = json.loads(out.getvalue())["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "deny")
        self.assertIn("rule 4", decision["permissionDecisionReason"])

    def test_the_hook_script_fails_open_on_a_fault(self):
        sys.path.insert(0, str(ROOT / "tools" / "hooks"))
        import precheck_lint  # noqa: PLC0415
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": 'git commit -m "a\nb"'}})
        out = io.StringIO()
        with mock.patch.object(lint, "evaluate", side_effect=RuntimeError("fault")), \
             mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload.encode()))), \
             redirect_stdout(out):
            self.assertEqual(precheck_lint.main(), 0)
        self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
