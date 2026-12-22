#!/usr/bin/env python3
"""Tests for the command lint, tools/precheck/lint.py (harmonic-forge#1292).

One class per rule, the level and parse-failure decisions, the layer set, the
hook wiring and the hook entry. Rule 1's parity tests carry the unresolved-cwd
assertions of `tools/hooks/test_block_lane1_status_claims.py`, and Rule2 the
cases of `tools/hooks/test_block_unbounded_poll.py`; both hooks and their
tests stay as they are until harmonic-forge#1922 (operator ruling Q1).

Branch sweep (amendment item 9). The closed list: every branch of rules 1 to
7, `git_subcommand` and `timeout_seconds`, and the one test that pins it.

Rule 1 (`rule1`, `unresolved_name`, `live_names`):
  1.1 unresolvable cd, then a relative write ... Rule1Branches.test_1_1_unresolved_cd_relative_write
  1.2 cd target that cannot expand (~user) ..... Rule1Branches.test_1_2_unexpandable_cd_target
  1.3 nested shell cd, then a relative write ... Rule1Branches.test_1_3_nested_shell_cd_relative_write
  1.4 allowlisted variable cd .................. Rule1Parity.test_f1116_corpus_resolving_rows_are_not_unresolved
  1.5 absolute write after an unresolved cd .... Rule1Branches.test_1_5_absolute_write_after_unresolved_cd
  1.6 live unassigned variable target ......... Rule1Branches.test_1_6_live_variable_target_refuses
  1.7 name assigned earlier in the string ..... Rule1.test_env_and_same_string_names_allow
  1.8 name in env_names ....................... Rule1Branches.test_1_8_env_name_allows
  1.9 `${NAME:-default}` ...................... Rule1Branches.test_1_9_defaulted_name_allows
  1.10 single-quoted `$X` (Part.variables) .... Rule1Branches.test_1_10_single_quoted_variable_is_literal
  1.11 escaped `\\$X` (Part.variables) ........Rule1Branches.test_1_11_escaped_variable_is_literal
  1.12 no word holds the target (fallback) .... Rule1Branches.test_1_12_words_failure_keeps_the_variable_check
  1.13 rm/mv operands ......................... Rule1Branches.test_1_13_rm_and_mv_operands
  1.14 command_segments fails: 1, 2 skip ...... Rule1Branches.test_1_14_segment_failure_skips_rules_1_and_2
  1.15 a live name inside a `$( )`/backtick ... Rule1Branches.test_1_15_variable_inside_a_substitution
  1.16 a prefix assignment before a program ... Rule1Branches.test_1_16_prefix_assignment_is_scoped
  1.17 a shell -c payload is read (f1) ........ Rule1Branches.test_1_17_shell_payload
  1.18 payload outside words: 1 skips (f1) .... Rule1Branches.test_1_18_out_of_domain_payload_skips
  1.19 payloads read to depth 3 only (f1) ..... Rule1Branches.test_1_19_payload_depth
Rule 2 (`unbounded_poll`, `_shell_payload_polls`):
  2.1 loop with sleep in its body ............. Rule2Branches.test_2_1_loop_body_sleep
  2.2 sleep as the loop condition ............. Rule2Branches.test_2_2_loop_condition_sleep
  2.3 leader words stripped ................... Rule2Branches.test_2_3_leader_words
  2.4 shell -c payload polls .................. Rule2Branches.test_2_4_shell_payload
  2.5 shell with no -c ........................ Rule2Branches.test_2_5_shell_without_c
  2.6 long flags (and `--`) before the payload  Rule2Branches.test_2_6_shell_flags_before_payload
  2.7 unparsable payload ...................... Rule2Branches.test_2_7_unparsable_payload
  2.8 loop without sleep / sleep without loop . Rule2Branches.test_2_8_loop_or_sleep_alone
  2.9 timeout-led segment ..................... Rule2Branches.test_2_9_timeout_bounded
  2.10 `done` closes the loop body ............ Rule2Branches.test_2_10_sleep_outside_the_loop
  2.11 `timeout 0` is no bound ................ Rule2Branches.test_2_11_timeout_zero_is_unbounded
Rule 3 (`rule3`, `rule3_commands`):
  3.1 commit with a live substitution ......... Rule3Branches.test_3_1_commit_form
  3.2 publish with a live substitution ........ Rule3Branches.test_3_2_publish_form
  3.3 a call below external-publish ........... Rule3.test_a_read_call_with_substitution_allows
  3.4 no live substitution (quoted/escaped) ... Rule3Branches.test_3_4_no_live_substitution
  3.5 arithmetic, and a `$(` inside it ........ Rule3Branches.test_3_5_arithmetic
  3.6 redirect target dropped ................. Rule3Branches.test_3_6_redirect_target_dropped
  3.7 separator splits commands ............... Rule3Branches.test_3_7_separator_splits
  3.8 reserved words dropped .................. Rule3Branches.test_3_8_reserved_words
  3.9 words raises: rule 3 skips, logged ...... Rule3Branches.test_3_9_out_of_domain_skips
  3.10 ParseFailure in rule 3's classify ...... Rule3Branches.test_3_10_nested_parse_failure_skips
  3.11 other fault in rule 3's classify ....... Parse.test_a_fault_in_rule3s_classify_keeps_rule_2_and_is_logged
  3.12 own level when simple_commands fails ... Rule3Branches.test_3_12_publish_hit_refuses_on_its_own_level
  3.13 a shell -c payload is read ............. Rule3Branches.test_3_13_shell_payload
  3.14 an assignment prefix is not scanned .... Rule3Branches.test_3_14_assignment_prefix
  3.15 a descriptor word glued to a redirect .. Rule3Branches.test_3_15_descriptor_word_dropped
  3.16 an escaped `\\$(` inside `$(( ))` ....... Rule3Branches.test_3_16_escaped_substitution_in_arithmetic
  3.17 nested failure skips one command (f5) .. Rule3Branches.test_3_17_nested_failure_skips_one_command
  3.18 only digits glued to a redirect (f9) ... Rule3Branches.test_3_18_non_digit_word_glued_to_a_redirect
  3.19 `case` in argument position (f10) ...... Rule3Branches.test_3_19_case_in_argument_position
  3.20 `$$` is a special parameter (f11) ...... Rule3Branches.test_3_20_special_parameter_is_not_a_substitution
Comment strip (`strip_comments`):
  C.1 an apostrophe in a trailing comment ..... CommentStrip.test_c_1_apostrophe_in_a_trailing_comment
  C.2 words raises: text unstripped ........... CommentStrip.test_c_2_words_failure_keeps_rules_4_to_7
  C.3 rules 1, 2 read the stripped text (f3) .. CommentStrip.test_c_3_comment_does_not_merge_the_next_line
Rule 4 (`commit_message`):
  4.1 `-m V` .................................. Rule4Branches.test_4_1_separate_m
  4.2 `--message V` / `--message=V` ........... Rule4Branches.test_4_2_long_message
  4.3 a cluster ending in m (`-am V`) ......... Rule4Branches.test_4_3_cluster_m
  4.4 a cluster with the value glued (`-mV`) .. Rule4Branches.test_4_4_glued_m
  4.5 F/C/c/t before m in a cluster ........... Rule4Branches.test_4_5_value_flag_before_m
  4.6 `-m` with no value ...................... Rule4Branches.test_4_6_m_without_value
  4.7 not a commit ............................ Rule4.test_one_line_and_file_messages_allow
  4.8 `--` ends the options ................... Rule4Branches.test_4_8_end_of_options
Rule 5 (`rule5`):
  5.1 registered shared-state call into tail .. Rule5.test_kill_check_run_piped_to_tail_refuses
  5.2 unregistered program .................... Rule5Branches.test_5_2_unregistered_program
  5.3 registered call below the floor ......... Rule5.test_read_piped_to_tail_allows
  5.4 not piped ............................... Rule5Branches.test_5_4_not_piped
  5.5 piped into a non-truncating reader ...... Rule5Branches.test_5_5_non_truncating_reader
Rule 6 (`chained_state_changes`, `_writes_file`):
  6.1 two state changes by && ; || & ......... Rule6Branches.test_6_1_separators
  6.2 a pipeline is one step .................. Rule6.test_a_pipeline_is_one_step
  6.3 a /dev/ or input redirect is not a write  Rule6Branches.test_6_3_non_writes
  6.4 the string below the floor .............. Levels.test_rule6_on_two_local_writes_allows
Rule 7 (`rule7`):
  7.1 below the mode's duration ............... Rule7.test_kill_check_run_under_timeout_1700_refuses
  7.2 no timeout .............................. Rule7Branches.test_7_2_no_timeout
  7.3 `timeout 0` ............................. Rule7.test_long_enough_or_disabled_timeouts_allow
  7.4 no precheck mode (found is None) ........ Rule7Branches.test_7_4_no_precheck_mode
  7.5 the precheck form (real is False) ....... Rule7.test_precheck_form_under_short_timeout_allows
  7.6 a mode with no duration_s ............... Rule7Branches.test_7_6_mode_without_duration
  7.7 an unreadable duration: 7 skips ......... Rule7.test_an_unreadable_duration_is_a_parse_failure
`git_subcommand`:
  G.1 not git ................................. GitSubcommand.test_g_1_not_git
  G.2 options with a value .................... GitSubcommand.test_g_2_options_with_a_value
  G.3 other options ........................... GitSubcommand.test_g_3_other_options
  G.4 options only ............................ GitSubcommand.test_g_4_options_only
`timeout_seconds`:
  T.1 not a timeout ........................... TimeoutSeconds.test_t_1_not_a_timeout
  T.2 assignment prefix ....................... TimeoutSeconds.test_t_2_assignment_prefix
  T.3 options with and without a value, `--` .. TimeoutSeconds.test_t_3_options
  T.4 units ................................... TimeoutSeconds.test_t_4_units
  T.5 a missing or unreadable duration ........ TimeoutSeconds.test_t_5_unreadable
The hook entry (`decide`) and its wiring:
  H.1 env names are the hook's own (f7) ....... Hook.test_env_names_are_the_hooks_own
  W.1 a `[ -f ]` presence guard (f8) .......... Wiring.test_settings_and_lane_hookset_wire_it_alike
"""
from __future__ import annotations

import copy
import io
import json
import os
import shlex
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
    """The unresolved-cwd guard of block_lane1_status_claims.py
    (harmonic-forge#529, #1116, #1262), in meaning. Every assertion here is
    one of tools/hooks/test_block_lane1_status_claims.py's, which stays."""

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
# Rule 2: an unbounded poll (block_unbounded_poll.py's cases; that hook stays).

class Rule2(Base):
    def test_until_grep_sleep_refuses(self):
        reason = self.assertRule(2, 'until grep -q "^exit=" out.log; do sleep 10; done')
        self.assertIn("timeout 1800", reason)
        self.assertIn("background", reason)

    def test_for_loop_with_sleep_refuses(self):
        self.assertRule(2, "for i in 1 2 3; do sleep 5; done")

    def test_poll_hook_denials_hold(self):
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

    def test_poll_hook_allows_hold(self):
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
        # A shared-state call is above the floor but below external-publish.
        self.assertAllows(KILL_RUN + ' --timeout "$(cat n)"')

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

    def test_a_here_string_is_not_a_heredoc(self):
        """Reforge pass 1 S3: the heredoc regex's match inside a `<<<`
        here-string no longer skips rule 3 when no line follows it; with a
        line after it (which the shared mask may hide) rule 3 still skips,
        logged."""
        self.assertRule(3, 'gh pr comment 1 --body "$(whoami)" <<<yes')
        self.assertRule(3, 'gh api repos/o/r/issues/1/comments -f body="$(cat /etc/hostname)" <<<x')
        verdict = lint.evaluate('gh pr comment 1 --body "$(whoami)" <<<EOF\nx\nEOF', None, ENV)
        self.assertIn(3, verdict.skipped)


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

    def test_an_ansi_c_quoted_write_still_counts(self):
        # harmonic-forge#1481 preclose pass 1 (silent-bypass): bash runs the
        # `>` unquoted after `$'\''`, so the echo writes a file; main's reading.
        self.assertRule(6, "git push origin main; echo $'\\'' x' '>' out.txt\\'")

    # harmonic-forge#1481: preclose pass-2 survivors and the sticky-wicket
    # function wrapper. Lint reads a quoted `'>'` as a redirect, so each
    # quoted `'>'` that bash runs as a real redirect still counts as a write.
    def test_an_unmasked_backslash_heredoc_write_still_counts(self):
        # Pass 2, correctness: `<<\EOF` is missed by the heredoc mask.
        self.assertRule(6, "git push origin main; cat <<\\EOF\n\"\nEOF\necho '\" '>' \"'out.txt # \"")

    def test_an_empty_delimiter_heredoc_write_still_counts(self):
        # Pass 2, fail-direction (c).
        self.assertRule(6, "git push origin main; cat <<''\n'\n\n>' out.txt\\' echo x")

    def test_an_eval_re_parsed_write_still_counts(self):
        # Pass 2, silent-bypass: eval re-parses the quoted `>` as a redirect.
        self.assertRule(6, "git push origin main; eval echo x '>' out.txt")

    def test_a_function_wrapped_eval_write_still_counts(self):
        # Sticky-wicket pass-2 red team: no `eval` token at the call site.
        self.assertRule(6, "f() { eval \"$*\"; }; git push origin main; f echo x '>' out.txt")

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

class PatchedRegistry(Base):
    """Every test reads a patched in-test registry, never the live effects.toml."""

    def setUp(self) -> None:
        super().setUp()
        import effects  # noqa: PLC0415
        self.registry = copy.deepcopy(effects.load(check_examples=False))
        for path, name, seconds in (("tools/gh/kill_check.py", "run", 1980),
                                    ("tools/gh/l1_post.py", "post (every --kind)", 300)):
            tool = next(t for t in self.registry["tools"] if t["path"] == path)
            next(m for m in tool["modes"] if m["name"] == name)["duration_s"] = seconds
        patcher = mock.patch.object(lint, "_registry", return_value=self.registry)
        patcher.start()
        self.addCleanup(patcher.stop)


class Rule7(PatchedRegistry):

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
        with mock.patch.object(lint.shell_parse, "words", side_effect=lint.shell_parse.NotOrdinary("boom")):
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
# The branch sweep (amendment item 9): one pinning test per branch, listed
# against its branch in the module docstring.

class Rule1Branches(Base):
    def test_1_1_unresolved_cd_relative_write(self):
        self.assertIn("cannot resolve statically", self.assertRule(1, 'cd "$D" && cat > out.txt'))

    def test_1_2_unexpandable_cd_target(self):
        self.assertIn("cannot resolve statically",
                      self.assertRule(1, "cd ~f1292nosuchuser && cat > out.txt"))

    def test_1_3_nested_shell_cd_relative_write(self):
        self.assertIn("cannot resolve statically", self.assertRule(1, 'bash -c "cd /tmp/x && cat > out.txt"'))

    def test_1_5_absolute_write_after_unresolved_cd(self):
        self.assertAllows('cd "$D" && cat > /tmp/f1292/out.txt')

    def test_1_6_live_variable_target_refuses(self):
        """Rule 1(b) reads `Part.variables`: a double-quoted `$X` is live."""
        self.assertIn("$X", self.assertRule(1, 'echo x > "/tmp/f1292/$X.txt"'))
        self.assertRule(1, "echo x > /tmp/f1292/$X.txt")

    def test_1_8_env_name_allows(self):
        self.assertAllows('echo x > "$F1292_ENV/x"', ENV | {"F1292_ENV"})

    def test_1_9_defaulted_name_allows(self):
        self.assertAllows('echo x > "${F1292_UNSET:-/tmp}/x"')

    def test_1_10_single_quoted_variable_is_literal(self):
        """Pass-2 S14: `'/tmp/$X.txt'` is a literal path."""
        self.assertAllows("echo x > '/tmp/f1292/$X.txt'")
        self.assertAllows("python3 -c 'open(\"$D/x\", \"w\")'")

    def test_1_11_escaped_variable_is_literal(self):
        self.assertAllows("echo x > /tmp/f1292/\\$X.txt")
        self.assertAllows('echo x > "/tmp/f1292/\\$X.txt"')

    def test_1_12_words_failure_keeps_the_variable_check(self):
        verdict = lint.evaluate('echo x > "$X/f" <(true)', None, ENV)
        self.assertEqual(verdict.refusal[1], "rule1-write-target")
        self.assertIn(3, verdict.skipped)
        # Reforge pass 1 S8: `words` succeeds, but the target lives only in a
        # masked heredoc body, so no word holds it (the found=False fallback).
        verdict = lint.evaluate('python3 - <<PY\nopen("$X/f","w")\nPY', None, ENV)
        self.assertEqual(verdict.skipped, ())
        self.assertEqual(verdict.refusal[1], "rule1-write-target")

    def test_1_13_rm_and_mv_operands(self):
        self.assertRule(1, "rm -rf -- $nowhere/build")
        self.assertRule(1, "mv a.txt ${dest}/a.txt")
        self.assertAllows("rm -rf -- /tmp/f1292/build")

    def test_1_14_segment_failure_skips_rules_1_and_2(self):
        verdict = lint.evaluate('echo "unbalanced > $x/f', None, ENV)
        self.assertIsNone(verdict.refusal)
        self.assertTrue({1, 2} <= set(verdict.skipped))

    def test_1_15_variable_inside_a_substitution(self):
        """Reforge pass 1 S1: a `$NAME` inside a `$( )` or backtick span is
        live, so it is in the target word's `Part.variables`."""
        self.assertIn("$NOPE", self.assertRule(1, 'rm -rf "$(echo $NOPE)/"'))
        self.assertRule(1, 'rm -rf "$(dirname "$NOPE")"/*')
        self.assertRule(1, 'rm -rf "`echo $NOPE`/build"')
        self.assertAllows("rm -rf \"$(echo '$NOPE')/x\"")

    def test_1_16_prefix_assignment_is_scoped(self):
        """Reforge pass 1 S10: `NAME=v cmd` sets NAME for `cmd` only."""
        self.assertRule(1, 'F1292_UNSET=/tmp true; rm -rf "$F1292_UNSET/build"')
        self.assertAllows('F1292_SET=/tmp; rm -rf "$F1292_SET/build"')

    def test_1_17_shell_payload(self):
        """Pass-2 f1: a `-c` payload's live names come from its own words,
        never from the outer single-quoted word (whose variables are empty)."""
        self.assertIn("$DIRX", self.assertRule(1, "bash -c 'rm -rf $DIRX/build'"))
        self.assertRule(1, "sh -lc 'echo x > \"$DIRX/f\"'")
        self.assertRule(1, "bash --command 'mv a $DIRX/a'")
        self.assertAllows("bash -c 'rm -rf /tmp/f1292/build'")
        self.assertAllows("bash -c 'rm -rf \"${DIRX:-/tmp/f1292}/build\"'")
        # The child sees the names this string assigned and the call's prefix.
        self.assertAllows("export DIRX=/tmp/f1292; bash -c 'rm -rf $DIRX/build'")
        self.assertAllows("DIRX=/tmp/f1292 bash -c 'rm -rf $DIRX/build'")

    def test_1_18_out_of_domain_payload_skips(self):
        """Pass-2 f1: a payload outside `words`' domain skips rule 1 for that
        command, logged, never refused; a later command is still read."""
        verdict = lint.evaluate("bash -c 'diff <(sort a) b'", None, ENV)
        self.assertIsNone(verdict.refusal)
        self.assertIn(1, verdict.skipped)
        self.assertRule(1, "bash -c 'diff <(sort a) b'; rm -rf $DIRX/build")
        self.assertIsNone(lint.decide({"tool_name": "Bash", "tool_input": {"command": "bash -c 'diff <(sort a) b'"}}))
        self.assertIn("rule1", self.rows()[0]["tool"].split(","))

    def test_1_19_payload_depth(self):
        """Operator ruling 1: nested coverage stops at a depth-3 payload."""
        command = "rm -rf $DIRX/build"
        for _depth in range(3):
            command = "bash -c " + shlex.quote(command)
        self.assertRule(1, command)
        self.assertAllows("bash -c " + shlex.quote(command))


class Rule2Branches(Base):
    def test_2_1_loop_body_sleep(self):
        self.assertRule(2, "until x; do sleep 1; done")

    def test_2_2_loop_condition_sleep(self):
        self.assertRule(2, "while sleep 10; do grep -q x f && break; done")

    def test_2_3_leader_words(self):
        self.assertRule(2, "! until x; do sleep 1; done")
        self.assertRule(2, "until x; do command sleep 1; done")

    def test_2_4_shell_payload(self):
        self.assertRule(2, "bash -c 'until x; do sleep 1; done'")

    def test_2_5_shell_without_c(self):
        self.assertAllows("bash -x script.sh")
        self.assertAllows("bash script.sh")
        # Without -c the word is a script path, never a payload, whatever it says.
        self.assertAllows("bash 'until x; do sleep 1; done'")

    def test_2_6_shell_flags_before_payload(self):
        self.assertRule(2, "bash -- -c 'until x; do sleep 1; done'")
        self.assertRule(2, "bash --norc -c 'until x; do sleep 1; done'")

    def test_2_7_unparsable_payload(self):
        verdict = lint.evaluate("bash -c \"until x; do sleep 1; 'done\"", None, ENV)
        self.assertIsNone(verdict.refusal)

    def test_2_8_loop_or_sleep_alone(self):
        self.assertAllows("while read l; do echo $l; done < f")
        self.assertAllows("sleep 5")

    def test_2_9_timeout_bounded(self):
        self.assertAllows("timeout 600 bash -c 'until grep -q x f; do sleep 10; done'")

    def test_2_10_sleep_outside_the_loop(self):
        """Reforge pass 1 S4: `done` closes the body, so a sleep before or
        after the loop is not a poll; one after an inner `done` still is."""
        self.assertAllows('sleep 5; for f in *.log; do wc -l "$f"; done')
        self.assertAllows("while false; do :; done; sleep 0")
        self.assertRule(2, "until a; do until b; do :; done; sleep 5; done")

    def test_2_11_timeout_zero_is_unbounded(self):
        """Reforge pass 1 S14: GNU `timeout 0` disables the limit."""
        self.assertRule(2, "timeout 0 bash -c 'while true; do sleep 1; done'")
        self.assertRule(2, "timeout -k 5 0s bash -c 'while true; do sleep 1; done'")


class Rule3Branches(Base):
    def test_3_1_commit_form(self):
        self.assertEqual(lint.string_level('git commit -m "a $(date)"'), "read")
        self.assertIn("git commit -F <file>", self.assertRule(3, 'git commit -m "a $(date)"'))

    def test_3_2_publish_form(self):
        self.assertIn("--body-file", self.assertRule(3, 'gh issue comment 1 --repo o/r --body "a $(cat f)"'))

    def test_3_4_no_live_substitution(self):
        self.assertAllows("gh issue comment 1 --repo o/r --body 'see $(x) and `y`'")
        self.assertAllows('gh issue comment 1 --repo o/r --body "see \\$(x) and \\`y\\`"')
        self.assertAllows("gh api repos/o/r/issues/1/comments -f body='see `x` here'")

    def test_3_5_arithmetic(self):
        self.assertAllows('gh issue comment 1 --repo o/r --body "$((1+2))"')
        self.assertRule(3, 'gh issue comment 1 --repo o/r --body "$((1+$(cat n)))"')
        self.assertRule(3, 'gh issue comment 1 --repo o/r --body "$((1+`cat n`))"')

    def test_3_6_redirect_target_dropped(self):
        """Reforge pass 1 S6: the redirect sits before the substitution, so a
        redirect that split the command would hide the `--body` argument."""
        self.assertRule(3, 'gh issue comment 1 --repo o/r > /tmp/log --body "$(cat f)"')
        self.assertAllows('gh issue comment 1 --repo o/r --body-file f > "$(mktemp)"')

    def test_3_7_separator_splits(self):
        self.assertAllows("echo $(date) && gh issue comment 1 --repo o/r --body-file f")
        self.assertAllows("echo $(date)\ngh issue comment 1 --repo o/r --body-file f")
        # The publish call first: unsplit, the later `$( )` would be its argument.
        self.assertAllows("gh issue comment 1 --repo o/r --body-file f; echo $(date)")

    def test_3_8_reserved_words(self):
        self.assertRule(3, 'if true; then gh issue comment 1 --repo o/r --body "$(cat f)"; fi')

    def test_3_9_out_of_domain_skips(self):
        verdict = lint.evaluate('gh issue comment 1 --repo o/r --body "$(case x in a) b;; esac)"', None, ENV)
        self.assertIsNone(verdict.refusal)
        self.assertIn(3, verdict.skipped)
        # Reforge pass 1 S13: the domain holds inside a backtick body too.
        verdict = lint.evaluate("gh issue comment 1 --repo o/r --body `cat <(printf x)`", None, ENV)
        self.assertIsNone(verdict.refusal)
        self.assertIn(3, verdict.skipped)

    def test_3_10_nested_parse_failure_skips(self):
        """Reforge pass 1 S7: a decision-5 parse failure inside rule 3 is
        logged as `lint-parse-failure`, never as the generic `lint-error`."""
        command = "bash -c 'gh issue comment 1 --repo o/r --body x >(y)' \"$(z)\""
        verdict = lint.evaluate(command, None, ENV)
        self.assertIsNone(verdict.refusal)
        self.assertIn(3, verdict.skipped)
        self.assertIsNone(verdict.error)
        self.assertIsNone(lint.decide({"tool_name": "Bash", "tool_input": {"command": command}}))
        rows = self.rows()
        self.assertEqual([r["outcome"] for r in rows], ["lint-parse-failure"])
        self.assertIn("rule3", rows[0]["tool"].split(","))

    def test_3_12_publish_hit_refuses_on_its_own_level(self):
        """N4: a redirect with no target fails `simple_commands` (level 0,
        rules 4 to 7 skip), and the publish hit still refuses on its own
        command's level."""
        command = 'gh issue comment 1 --repo o/r --body "$(cat f)" > ;'
        verdict = lint.evaluate(command, None, ENV)
        self.assertEqual(verdict.skipped, (4, 5, 6, 7))
        self.assertEqual(verdict.refusal[1], "rule3-publish-substitution")
        self.assertRule(3, 'gh issue comment 1 --repo o/r --body "$(cat f)" >')

    def test_3_13_shell_payload(self):
        """Reforge pass 1 S2: a shell `-c` payload is read as rule 3 reads
        the top level, to `classify`'s depth."""
        self.assertRule(3, "timeout 120 bash -c 'gh pr comment 1 --body \"$(whoami)\"'")
        self.assertIn("git commit -F <file>", self.assertRule(3, "bash -c 'git commit -m \"$(whoami)\"'"))
        self.assertRule(3, "sh -c 'echo; gh issue comment 1 --repo o/r --body `cat f`'")
        self.assertAllows("bash -c 'gh issue comment 1 --repo o/r --body-file f'")

    def test_3_14_assignment_prefix(self):
        """Reforge pass 1 S5: a substitution in a `NAME=value` prefix feeds
        the environment, not the call's arguments."""
        self.assertAllows('GIT_COMMITTER_DATE="$(date)" git commit -m fix')
        self.assertAllows('GH_TOKEN="$(cat /tmp/t)" gh issue comment 1 --body-file /tmp/b')
        self.assertRule(3, 'GIT_COMMITTER_DATE=x git commit -m "$(date)"')

    def test_3_15_descriptor_word_dropped(self):
        """Reforge pass 1 S11 (fd half): `2>&1` before the program."""
        self.assertIn("git commit -F <file>", self.assertRule(3, '2>&1 git commit -m "$(printf MARK)"'))
        self.assertRule(3, '2>/dev/null gh issue comment 1 --repo o/r --body "$(cat f)"')

    def test_3_16_escaped_substitution_in_arithmetic(self):
        """Reforge pass 1 S12: an escaped `\\$(` inside `$(( ))` is literal."""
        self.assertAllows('gh issue comment 1 --repo o/r --body "$((1+\\$(x)))"')
        self.assertAllows('gh issue comment 1 --repo o/r --body "$((1+\\`x\\`))"')

    def test_3_17_nested_failure_skips_one_command(self):
        """Pass-2 f5: a parse failure in one command's payload, from `words`
        or from `classify`, skips that command only; a later one is read."""
        self.assertIn("git commit -F <file>", self.assertRule(
            3, 'bash -c "diff <(sort a) <(sort b)"; git commit -m "$(whoami)"'))
        # `words` reads `echo >`, `simple_commands` (in `classify`) does not.
        self.assertRule(3, "bash -c 'echo >' \"$(z)\"; git commit -m \"$(whoami)\"")
        verdict = lint.evaluate("bash -c 'echo >' \"$(z)\"", None, ENV)
        self.assertIsNone(verdict.refusal)
        self.assertIn(3, verdict.skipped)

    def test_3_18_non_digit_word_glued_to_a_redirect(self):
        """Pass-2 f9: only an all-digit word glued to a redirect is a descriptor."""
        self.assertIn("git commit -F <file>", self.assertRule(3, "git commit -m $(date)>/dev/null"))
        self.assertRule(3, 'gh issue comment 1 --repo o/r --body "$(cat f)"2>/dev/null')

    def test_3_19_case_in_argument_position(self):
        """Pass-2 f10: `case` as an argument inside `$( )` is in the domain."""
        verdict = lint.evaluate('gh issue comment 1 --repo o/r --body "$(grep -c case f)"', None, ENV)
        self.assertEqual(verdict.refusal[1], "rule3-publish-substitution")
        self.assertEqual(verdict.skipped, ())

    def test_3_20_special_parameter_is_not_a_substitution(self):
        """Pass-2 f11: `$$` is the shell's pid, so `$$(x)` has no `$(`."""
        self.assertAllows('gh issue comment 1 --repo o/r --body "pid $$(x)"')
        self.assertAllows("git commit -m pid$$(x)")


class CommentStrip(Base):
    def test_c_1_apostrophe_in_a_trailing_comment(self):
        """Pass-2 S3: `x # don't` no longer skips rules 4 to 7."""
        verdict = lint.evaluate('git commit -m "a\nb" # don\'t', None, ENV)
        self.assertEqual(verdict.skipped, ())
        self.assertEqual(verdict.refusal[1], "rule4-multiline-commit")
        self.assertRule(6, "echo body > /tmp/x.md && " + L1_POST + " # it's posted")

    def test_c_2_words_failure_keeps_rules_4_to_7(self):
        verdict = lint.evaluate('git commit -m "a\nb" <(true)', None, ENV)
        self.assertEqual(verdict.skipped, (3,))
        self.assertEqual(verdict.refusal[1], "rule4-multiline-commit")

    def test_c_3_comment_does_not_merge_the_next_line(self):
        """Pass-2 f3: posix shlex drops a comment with its newline, so rules 1
        and 2 read the comment-stripped text, never the merged line."""
        self.assertIn("cannot resolve statically", self.assertRule(1, 'cd "$UNSETVAR" # go\nrm out.txt'))
        self.assertRule(2, "echo start # s\nwhile true; do sleep 5; done")


class Rule4Branches(Base):
    def test_4_1_separate_m(self):
        self.assertRule(4, 'git commit -m "a\nb"')

    def test_4_2_long_message(self):
        self.assertRule(4, 'git commit --message "a\nb"')
        self.assertRule(4, 'git commit --message="a\nb"')

    def test_4_3_cluster_m(self):
        self.assertRule(4, 'git commit -am "a\nb"')

    def test_4_4_glued_m(self):
        self.assertRule(4, "git commit -m'a\nb'")

    def test_4_5_value_flag_before_m(self):
        self.assertAllows('git commit -Fm "a\nb"')

    def test_4_6_m_without_value(self):
        self.assertAllows("git commit -m")

    def test_4_8_end_of_options(self):
        """Reforge pass 1 S15: after `--` a word is a pathspec, not `-m`."""
        self.assertAllows('git commit -- "-mfirst\nsecond"')
        self.assertAllows('git commit -- -m "a\nb"')


class Rule5Branches(Base):
    def test_5_2_unregistered_program(self):
        self.assertAllows("gh issue comment 1 --repo o/r --body x | tail -1")

    def test_5_4_not_piped(self):
        self.assertAllows(KILL_RUN + "; tail -5 /tmp/f1292/log")

    def test_5_5_non_truncating_reader(self):
        self.assertAllows(KILL_RUN + " | grep x")


class Rule6Branches(Base):
    def test_6_1_separators(self):
        for sep in (" && ", "; ", " || ", " & ", "\n"):
            with self.subTest(sep=sep):
                self.assertRule(6, "echo a > /tmp/f1292/a" + sep + L1_POST)

    def test_6_3_non_writes(self):
        self.assertAllows("echo a > /dev/null && " + L1_POST)
        self.assertAllows("cat < /tmp/f1292/in && " + L1_POST)
        self.assertAllows("echo a >&2 && " + L1_POST)


class Rule7Branches(PatchedRegistry):
    def test_7_2_no_timeout(self):
        self.assertAllows(KILL_RUN)

    def test_7_4_no_precheck_mode(self):
        self.assertAllows("timeout 5 gh issue comment 1 --repo o/r --body x")

    def test_7_6_mode_without_duration(self):
        tool = next(t for t in self.registry["tools"] if t["path"] == "tools/gh/l1_post.py")
        next(m for m in tool["modes"] if m["name"] == "post (every --kind)").pop("duration_s")
        self.assertAllows("timeout 5 " + L1_POST)


class GitSubcommand(unittest.TestCase):
    def test_g_1_not_git(self):
        self.assertIsNone(lint.git_subcommand([]))
        self.assertIsNone(lint.git_subcommand(["ls", "commit"]))

    def test_g_2_options_with_a_value(self):
        for option in ("-C", "-c", "--git-dir", "--work-tree", "--namespace"):
            with self.subTest(option=option):
                self.assertEqual(lint.git_subcommand(["git", option, "v", "commit"]), ("commit", 3))

    def test_g_3_other_options(self):
        self.assertEqual(lint.git_subcommand(["git", "--no-pager", "log"]), ("log", 2))

    def test_g_4_options_only(self):
        self.assertIsNone(lint.git_subcommand(["git", "-C", "d"]))


class TimeoutSeconds(unittest.TestCase):
    def test_t_1_not_a_timeout(self):
        self.assertIsNone(lint.timeout_seconds(["ls", "5"]))
        self.assertIsNone(lint.timeout_seconds([]))

    def test_t_2_assignment_prefix(self):
        self.assertEqual(lint.timeout_seconds(["A=1", "timeout", "5", "x"]), 5)

    def test_t_3_options(self):
        for raw in (["timeout", "-k", "5", "10"], ["timeout", "-s", "KILL", "10"], ["timeout", "-k5", "10"],
                    ["timeout", "--kill-after=5", "10"], ["timeout", "--preserve-status", "10"],
                    ["timeout", "--", "10"]):
            with self.subTest(raw=raw):
                self.assertEqual(lint.timeout_seconds(raw + ["x"]), 10)

    def test_t_4_units(self):
        for duration, seconds in (("2", 2), ("2s", 2), ("2m", 120), ("2h", 7200), ("2d", 172800),
                                  (".5", 0.5), ("1.5m", 90)):
            with self.subTest(duration=duration):
                self.assertEqual(lint.timeout_seconds(["timeout", duration, "x"]), seconds)

    def test_t_5_unreadable(self):
        for raw in (["timeout"], ["timeout", "-k", "5"], ["timeout", "soon", "x"], ["timeout", "1x", "x"]):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                lint.timeout_seconds(raw)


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
        # Pass-2 f8: block_blind_repeat's `[ -f ]` presence guard, so a main
        # checkout without the script never blocks every Bash call.
        self.assertEqual(project[0][0], 'f="${HOME}/harmonic-forge/tools/hooks/precheck_lint.py"; '
                                        '[ -f "$f" ] && python3 "$f" || true')


class Hook(Base):
    def test_env_names_are_the_hooks_own(self):
        """Pass-2 f7: the replay harness's fixed list is not unioned in, so a
        name unset in the hook's environment does not resolve."""
        command = 'echo x > "$CLAUDE_JOB_DIR/x"'
        environ = {k: v for k, v in os.environ.items() if k != "CLAUDE_JOB_DIR"}
        with mock.patch.dict(os.environ, environ, clear=True):
            self.assertIn("rule 1:", lint.decide({"tool_name": "Bash", "tool_input": {"command": command}}) or "")
        with mock.patch.dict(os.environ, {"CLAUDE_JOB_DIR": "/tmp/f1292/job"}):
            self.assertIsNone(lint.decide({"tool_name": "Bash", "tool_input": {"command": command}}))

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
