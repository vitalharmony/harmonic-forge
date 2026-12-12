"""harmonic-forge#785: `strip_invocation_prefix`'s #782 shell unwrap is opt-out.

Gate classifiers want `bash -c "<script>"` unwrapped to the command inside;
write guards must see the nested shell itself, or their nested-shell rules
never fire.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

HOOK_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(HOOK_DIR))
from shell_parse import strip_invocation_prefix  # noqa: E402

NESTED = ["bash", "-c", "echo x > y"]


class UnwrapShellsTests(unittest.TestCase):
    def test_default_unwraps_a_nested_shell(self):
        self.assertEqual(strip_invocation_prefix(list(NESTED)), ["echo", "x", ">", "y"])

    def test_unwrap_shells_false_leaves_the_nested_shell_intact(self):
        self.assertEqual(strip_invocation_prefix(list(NESTED), unwrap_shells=False), NESTED)

    def test_unwrap_shells_false_still_strips_gh_as(self):
        self.assertEqual(
            strip_invocation_prefix(["gh-as", "vitalharmony", "gh", "pr", "view"], unwrap_shells=False),
            ["gh", "pr", "view"],
        )

    def test_dash_and_ksh_unwrap_like_bash(self):
        for shell in ("dash", "ksh"):
            with self.subTest(shell=shell):
                self.assertEqual(
                    strip_invocation_prefix([shell, "-c", "echo x > y"]),
                    ["echo", "x", ">", "y"],
                )

    def test_dash_ksh_unwrap_shells_false_leaves_them_intact(self):
        for shell in ("dash", "ksh"):
            with self.subTest(shell=shell):
                tokens = [shell, "-c", "echo x > y"]
                self.assertEqual(strip_invocation_prefix(list(tokens), unwrap_shells=False), tokens)


class TimeoutNiceStdbufTests(unittest.TestCase):
    """harmonic-forge#787: these three were missing from the strip set
    entirely, so a classifier/guard downstream saw `timeout`/`nice`/`stdbuf`
    as the invoked program rather than a wrapper -- allowing every one of
    them to hide a write or a `gh` mutation from every caller of this
    function (batch_auth/model_tier_gate/enforce_belt_arming/etc. included).
    """

    def test_timeout_bare(self):
        self.assertEqual(strip_invocation_prefix(["timeout", "5", "tee", "y"]), ["tee", "y"])

    def test_timeout_with_flags_and_long_duration(self):
        self.assertEqual(
            strip_invocation_prefix(["timeout", "-k", "10", "-s", "TERM", "30", "tee", "y"]),
            ["tee", "y"],
        )
        self.assertEqual(
            strip_invocation_prefix(["timeout", "--kill-after=10", "30", "tee", "y"]),
            ["tee", "y"],
        )

    def test_nice_bare(self):
        self.assertEqual(strip_invocation_prefix(["nice", "tee", "y"]), ["tee", "y"])

    def test_nice_with_adjustment_forms(self):
        self.assertEqual(strip_invocation_prefix(["nice", "-n", "10", "tee", "y"]), ["tee", "y"])
        self.assertEqual(strip_invocation_prefix(["nice", "-10", "tee", "y"]), ["tee", "y"])
        self.assertEqual(
            strip_invocation_prefix(["nice", "--adjustment=10", "tee", "y"]), ["tee", "y"]
        )

    def test_nice_attached_n_value_and_double_dash(self):
        """Preclose finding (4 of 5 refuters converged on this): `-n10` is a
        valid getopt attached-value form, and `--` is nice's own end-of-options
        marker. Both slipped past a single-token peek in an earlier draft."""
        self.assertEqual(strip_invocation_prefix(["nice", "-n10", "tee", "y"]), ["tee", "y"])
        self.assertEqual(strip_invocation_prefix(["nice", "-n-5", "tee", "y"]), ["tee", "y"])
        self.assertEqual(strip_invocation_prefix(["nice", "--", "tee", "y"]), ["tee", "y"])

    def test_stdbuf_combined_and_separate_flags(self):
        self.assertEqual(strip_invocation_prefix(["stdbuf", "-oL", "tee", "y"]), ["tee", "y"])
        self.assertEqual(
            strip_invocation_prefix(["stdbuf", "-o", "L", "-e", "L", "tee", "y"]), ["tee", "y"]
        )

    def test_stacked_prefixes_all_strip(self):
        self.assertEqual(
            strip_invocation_prefix(["nice", "timeout", "5", "env", "tee", "y"]), ["tee", "y"]
        )

    def test_timeout_wraps_nested_shell_and_still_unwraps(self):
        self.assertEqual(
            strip_invocation_prefix(["timeout", "5", "bash", "-c", "echo x > y"]),
            ["echo", "x", ">", "y"],
        )

    def test_negatives_unaffected(self):
        # A bare cat/tee with no prefix at all is untouched.
        self.assertEqual(strip_invocation_prefix(["cat", "/tmp/x"]), ["cat", "/tmp/x"])

    def test_wrapped_commands_own_flags_survive_intact(self):
        """test-honesty finding: a negative that never runs the new
        timeout/nice/stdbuf branches at all (e.g. a bare `cat`) stays green
        under any mutation of those branches and proves nothing about them.
        This one does exercise them: it fails if the option-stripping loop
        over-consumes into the WRAPPED command's own flags, not just the
        wrapper's."""
        self.assertEqual(
            strip_invocation_prefix(["timeout", "5", "tee", "-a", "/tmp/x"]),
            ["tee", "-a", "/tmp/x"],
        )
        self.assertEqual(
            strip_invocation_prefix(["nice", "-n5", "sed", "-i", "s/a/b/", "/tmp/x"]),
            ["sed", "-i", "s/a/b/", "/tmp/x"],
        )
        self.assertEqual(
            strip_invocation_prefix(["stdbuf", "-oL", "cp", "-r", "/tmp/a", "/tmp/x"]),
            ["cp", "-r", "/tmp/a", "/tmp/x"],
        )



# harmonic-forge#1289: `simple_commands` and `substitution_bodies`, additive.
from shell_parse import GroupMarker, SimpleCommand, simple_commands, substitution_bodies  # noqa: E402


def _programs(command: str) -> list[str]:
    return [item.argv[0] for item in simple_commands(command)
            if isinstance(item, SimpleCommand) and item.argv]


class SimpleCommandsTests(unittest.TestCase):
    def test_fd_dup_is_not_a_program(self):
        self.assertEqual(_programs("x 2>&1 | tee /tmp/a"), ["x", "tee"])
        first = simple_commands("x 2>&1 | tee /tmp/a")[0]
        # The descriptor digit stays in argv: shlex cannot tell `2>&1` from
        # `2 >&1`, so it is never dropped (harmonic-forge#1289 pass 1).
        self.assertEqual(first.argv, ["x", "2"])
        self.assertEqual(first.redirects, [(">&", None)])

    def test_redirect_target_is_recorded(self):
        (item,) = simple_commands("cat a >/tmp/out 2>>/tmp/err")
        self.assertEqual(item.argv, ["cat", "a", "2"])
        self.assertEqual(item.redirects, [(">", "/tmp/out"), (">>", "/tmp/err")])

    def test_spaced_digit_before_redirect_is_an_argument(self):
        (item,) = simple_commands("mv /tmp/a 2 > /dev/null")
        self.assertEqual(item.argv, ["mv", "/tmp/a", "2"])

    def test_hash_is_not_a_comment(self):
        # shlex's default would start a comment here and join the next line.
        self.assertEqual(_programs("ls /tmp # list\nrm -rf /srv/x"), ["ls", "rm"])
        self.assertEqual(_programs("echo a#b; rm x"), ["echo", "rm"])

    def test_merged_operators_split(self):
        self.assertEqual(simple_commands("a&&(b)"), [
            SimpleCommand(["a"], [], None, "&&"), GroupMarker("open"),
            SimpleCommand(["b"], [], "(", ")"), GroupMarker("close")])
        self.assertEqual(simple_commands("x);"), [SimpleCommand(["x"], [], None, ")"), GroupMarker("close")])
        self.assertEqual(simple_commands("diff <(ls a)"), [
            SimpleCommand(["diff"], [], None, "<("), GroupMarker("open"),
            SimpleCommand(["ls", "a"], [], "<(", ")"), GroupMarker("close")])

    def test_redirect_ampersand_to_file_is_a_target(self):
        (item,) = simple_commands("ls >& ~/f")
        self.assertEqual(item.redirects, [(">&", "~/f")])
        (dup,) = simple_commands("ls 1>&2")
        self.assertEqual(dup.redirects, [(">&", None)])

    def test_reserved_words_are_stripped(self):
        self.assertEqual(_programs("for f in a; do rm x; done"), ["for", "rm"])
        self.assertEqual(_programs("if test -f a; then cat a; fi"), ["test", "cat"])

    def test_heredoc_delimiter_is_not_a_program(self):
        self.assertEqual(_programs("cat <<EOF > /tmp/x\nhello world\nEOF\necho done"), ["cat", "echo"])
        self.assertEqual(_programs("cat <<-'END'\n\tbody\n\tEND\n"), ["cat"])

    def test_unparseable_raises(self):
        for text in ('echo "open', "cat >", "x > ; y"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                simple_commands(text)

    def test_substitution_bodies(self):
        self.assertEqual(substitution_bodies("a$(b $(c))d"), ["b $(c)"])
        self.assertEqual(substitution_bodies("`x y`z$(w)"), ["x y", "w"])
        self.assertEqual(substitution_bodies("plain"), [])
        for text in ("$(open", "`open"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                substitution_bodies(text)


# harmonic-forge#1840: command_segments and simple_commands read bash's words.
import shell_parse  # noqa: E402
from shell_parse import command_segments  # noqa: E402


class BashWordsTests(unittest.TestCase):
    def test_ac1_a_mid_word_hash_stays_in_the_word(self):
        self.assertEqual(command_segments("gh issue close 12 --comment done#now"),
                         [["gh", "issue", "close", "12", "--comment", "done#now"]])
        self.assertEqual(command_segments("git commit -m done#now"),
                         [["git", "commit", "-m", "done#now"]])

    def test_a_raising_tail_falls_back_to_mains_reading(self):
        """harmonic-forge#1840 two-pass sticky-wicket PATCH (Q3): a kept
        mid-word `#` tail shlex cannot lex never raises where main parsed;
        the result is main's reading, so the merge is still seen."""
        for tail in ("echo merged#$'it\\'s'", "echo done#\\"):
            cmd = "gh pr merge 1889 --repo vitalharmony/harmonic-forge --squash && " + tail
            with self.subTest(cmd=cmd):
                segments = command_segments(cmd)
                self.assertEqual(segments[0][:3], ["gh", "pr", "merge"])

    def test_command_segments_equal_plain_words(self):
        # TC6 (test_consent_ticket) proves plain_words equals bash on this
        # corpus, so equality with plain_words is the bash check by composition.
        import random

        import consent_ticket
        from test_consent_ticket import _ALPHABET, _FIXED
        rng = random.Random(1840)
        corpus = list(_FIXED) + ["".join(rng.choice(_ALPHABET) for _ in range(rng.randint(1, 14)))
                                 for _ in range(20000)]
        accepted = 0
        for s in corpus:
            command = f"dump {s} END"
            parsed = consent_ticket.plain_words(command)
            if parsed is None:
                continue
            accepted += 1
            self.assertEqual(command_segments(command), parsed, repr(s))
        self.assertGreaterEqual(accepted, 1000)
        for s in ("done#now", '";"', '"&"'):
            self.assertIsNotNone(consent_ticket.plain_words(f"dump {s} END"), s)

    def test_ac2_a_quoted_separator_never_splits(self):
        (item,) = simple_commands("find . -exec rm {} ';'")
        self.assertEqual(item.argv, ["find", ".", "-exec", "rm", "{}", ";"])
        self.assertIsNone(item.sep_after)
        for command, want in (('echo ";" gh', ["echo", ";", "gh"]),
                              ("echo '&&' b", ["echo", "&&", "b"]),
                              ("find . -exec rm {} \\;", ["find", ".", "-exec", "rm", "{}", ";"]),
                              ('echo "(" x', ["echo", "(", "x"]),
                              ("echo '|' y", ["echo", "|", "y"]),
                              ("echo 'a\nb' c", ["echo", "a\nb", "c"]),
                              ("echo '\n' c", ["echo", "\n", "c"])):
            with self.subTest(command=command):
                self.assertEqual(command_segments(command), [want])
        self.assertEqual(command_segments("a ; b"), [["a"], ["b"]])

    def test_ac3_one_plain_word_set(self):
        import batch_auth
        import consent_ticket
        self.assertIs(consent_ticket.PLAIN, shell_parse.PLAIN)
        for code in range(256):
            ch = chr(code)
            if ch == " ":
                continue
            with self.subTest(ch=ch):
                want = ch in shell_parse.PLAIN
                self.assertEqual(bool(batch_auth._PLAIN_COMMAND_RE.fullmatch(ch)), want)
                self.assertEqual(bool(batch_auth._PLAIN_COMMAND_RE.fullmatch(f"a{ch}b c")), want)

    def test_a_nul_in_the_input_is_never_dropped_and_never_splits(self):
        self.assertEqual(command_segments('echo a\x00b ";" c'), [["echo", "a\x00b", ";", "c"]])
        self.assertEqual(command_segments("a\x00 ; '\x00;'"), [["a\x00"], ["\x00;"]])
        (item,) = simple_commands("echo a\x00b ';'")
        self.assertEqual(item.argv, ["echo", "a\x00b", ";"])

    def test_comments_are_bashs(self):
        import block_irreversible_ops
        self.assertTrue(block_irreversible_ops.find_concerns("git clean -fdx # it's fine"))
        segments = command_segments("true # don't\ngh pr merge 5 --repo o/r --admin # won't")
        self.assertIn(["gh", "pr", "merge", "5", "--repo", "o/r", "--admin"], segments)
        self.assertEqual(command_segments("echo a # '('\necho ';' x"), [["echo", "a"], ["echo", ";", "x"]])
        self.assertEqual(command_segments("printf x a#b # c"), [["printf", "x", "a#b"]])

    def test_a_line_continuation_is_deleted(self):
        self.assertEqual(command_segments("git \\\n clean -fdx"), [["git", "clean", "-fdx"]])


if __name__ == "__main__":
    unittest.main()
