"""harmonic-forge#785: `strip_invocation_prefix`'s #782 shell unwrap is opt-out.

Gate classifiers want `bash -c "<script>"` unwrapped to the command inside;
write guards must see the nested shell itself, or their nested-shell rules
never fire.
"""
from __future__ import annotations

import sys
import time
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

    def test_tilde_words_mark_only_unquoted_unescaped_tildes(self):
        # harmonic-forge#1919: shlex strips quotes, so only the raw text proves
        # which words bash tilde-expands.
        (item,) = simple_commands("""echo '~/a' "~/b" ~/c \\~/d x~/e ~ ~'/f' ~"/g" ~\\/h ~/i"j\"""")
        self.assertEqual(item.argv, ["echo", "~/a", "~/b", "~/c", "~/d", "x~/e", "~", "~/f", "~/g", "~/h",
                                     "~/ij"])
        self.assertEqual(item.tilde_words, (3, 6, 10))

    def test_tilde_words_mark_an_unquoted_tilde_user_name(self):
        # harmonic-forge#1919 sticky-wicket PATCH: bash expands `~name` too;
        # `~+`, `~-` and `~N` stay unmarked, so the gate refuses them.
        (item,) = simple_commands("""echo ~root ~root/x '~root' ~ro"o"t ~root"/x" \\~root ~+ ~- ~1""")
        self.assertEqual(item.argv, ["echo", "~root", "~root/x", "~root", "~root", "~root/x", "~root", "~+", "~-",
                                     "~1"])
        self.assertEqual(item.tilde_words, (1, 2))

    def test_tilde_words_after_a_whitespace_run(self):
        # harmonic-forge#1919 pass 2: shlex consumes one delimiter itself, so
        # only a run of two or more makes `_raw_start` skip whitespace.
        (item,) = simple_commands("echo  ~/a\t\t~/b \t ~/c  '~/d'")
        self.assertEqual(item.argv, ["echo", "~/a", "~/b", "~/c", "~/d"])
        self.assertEqual(item.tilde_words, (1, 2, 3))

    def test_a_lone_tilde_at_the_end_or_before_an_operator_is_marked(self):
        # harmonic-forge#1919 pass 2: the end-of-text and operator branches.
        for text in ("cd ~", "cd ~;", "cd ~|cat", "(cd ~)", "cd ~ && ls"):
            with self.subTest(text=text):
                first = next(i for i in simple_commands(text) if hasattr(i, "argv"))
                self.assertEqual((first.argv, first.tilde_words), (["cd", "~"], (1,)))

    def test_tilde_words_index_the_raw_argv_alongside_fd_candidates(self):
        # harmonic-forge#1919 pass 2: both are indices into the raw argv.
        (item,) = simple_commands("python3 t.py 2>/dev/null --body ~/n")
        self.assertEqual(item.argv, ["python3", "t.py", "2", "--body", "~/n"])
        self.assertEqual((item.fd_candidates, item.tilde_words), ((2,), (4,)))

    def test_tilde_words_after_an_operator(self):
        self.assertEqual(simple_commands("a;~/x")[1].tilde_words, (0,))
        for text in ("a|'~/x'", "a|\\~/x"):
            with self.subTest(text=text):
                second = simple_commands(text)[1]
                self.assertEqual((second.argv, second.tilde_words), (["~/x"], ()))

    def test_tilde_words_count_from_after_stripped_reserved_words(self):
        first = simple_commands("if python3 t.py --body ~/n; then :; fi")[0]
        self.assertEqual(first.argv, ["python3", "t.py", "--body", "~/n"])
        self.assertEqual(first.tilde_words, (3,))

    def test_substitution_bodies(self):
        self.assertEqual(substitution_bodies("a$(b $(c))d"), ["b $(c)"])
        self.assertEqual(substitution_bodies("`x y`z$(w)"), ["x y", "w"])
        self.assertEqual(substitution_bodies("plain"), [])
        for text in ("$(open", "`open"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                substitution_bodies(text)


# harmonic-forge#1840: one plain-word set (AC2 and AC1 deferred, Q6).
import shell_parse  # noqa: E402


class PlainWordSetTests(unittest.TestCase):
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



# --------------------------------------------------------------------------
# harmonic-forge#1292 amendment item 9: the `words()` lexer table. One row per
# quoting kind, escape rule, comment rule, operator boundary and nested
# substitution, then the hard rows (N7), then every out-of-domain construct
# (item 4) asserting NotOrdinary.
#
# A row's expectation is one entry per token: ("op", text), ("#", text), or a
# word as a list of (text, quoting, live substitution count, variables).

def _summary(tokens):
    out = []
    for token in tokens:
        if isinstance(token, shell_parse.Word):
            out.append([(p.text, p.quoting, len(p.substitutions), p.variables) for p in token.parts])
        else:
            out.append(("op" if token.kind == "op" else "#", token.text))
    return out


def _w(*parts):
    return [(text, quoting, subs, tuple(names)) for text, quoting, subs, *names in parts]


LEXER_TABLE = [
    # quoting kinds
    ("none", "abc", [_w(("abc", "none", 0))]),
    ("single", "'a $(b) `c` $D'", [_w(("a $(b) `c` $D", "single", 0))]),
    ("double", '"a b"', [_w(("a b", "double", 0))]),
    ("ansi-c", "$'a\\nb'", [_w(("a\nb", "ansi-c", 0))]),
    ("mixed parts", "x'y'\"z\"", [_w(("x", "none", 0), ("y", "single", 0), ("z", "double", 0))]),
    # escape rules
    ("unquoted backslash escapes", "a\\ b", [_w(("a b", "none", 0))]),
    ("unquoted line continuation", "ab\\\ncd", [_w(("abcd", "none", 0))]),
    ("double: the four escapes", '"\\$ \\` \\" \\\\"', [_w(('$ ` " \\', "double", 0))]),
    ("double: other backslash literal", '"\\n"', [_w(("\\n", "double", 0))]),
    ("double: line continuation", '"a\\\nb"', [_w(("ab", "double", 0))]),
    ("single: no escape", "'a\\'", [_w(("a\\", "single", 0))]),
    # comment rules
    ("comment at word start", "x # c", [_w(("x", "none", 0)), ("#", "# c")]),
    ("comment ends at newline", "x #c\ny", [_w(("x", "none", 0)), ("#", "#c"), ("op", "\n"), _w(("y", "none", 0))]),
    ("comment after an operator", "a;#b", [_w(("a", "none", 0)), ("op", ";"), ("#", "#b")]),
    ("quoted hash", "'#x'", [_w(("#x", "single", 0))]),
    # operator boundaries
    ("separators", "a&&b||c;d|e&f", [
        _w(("a", "none", 0)), ("op", "&&"), _w(("b", "none", 0)), ("op", "||"), _w(("c", "none", 0)),
        ("op", ";"), _w(("d", "none", 0)), ("op", "|"), _w(("e", "none", 0)), ("op", "&"),
        _w(("f", "none", 0))]),
    ("redirects", "a 2>&1 >>f <g", [
        _w(("a", "none", 0)), _w(("2", "none", 0)), ("op", ">&"), _w(("1", "none", 0)), ("op", ">>"),
        _w(("f", "none", 0)), ("op", "<"), _w(("g", "none", 0))]),
    ("group", "(a)", [("op", "("), _w(("a", "none", 0)), ("op", ")")]),
    ("quoted operator", "'a;b' \"c|d\"", [_w(("a;b", "single", 0)), _w(("c|d", "double", 0))]),
    # nested substitution and variables
    ("dollar paren", "$(a)", [_w(("$(a)", "none", 1))]),
    ("backtick", "`a`", [_w(("`a`", "none", 1))]),
    ("double-quoted dollar paren", '"x $(a b) y"', [_w(("x $(a b) y", "double", 1))]),
    ("variables", "$A${B}\"$C\"'$D'", [_w(("$A${B}", "none", 0, "A", "B"), ("$C", "double", 0, "C"),
                                          ("$D", "single", 0))]),
    ("defaulted brace", "${A:-/tmp}", [_w(("${A:-/tmp}", "none", 0, "A"))]),
    ("special parameters", "$1 $@ $?", [_w(("$1", "none", 0)), _w(("$@", "none", 0)), _w(("$?", "none", 0))]),
    ("lone dollar", "a$ $", [_w(("a$", "none", 0)), _w(("$", "none", 0))]),
    # the hard rows (N7)
    ("escaped dollar paren in double", '"\\$(x)"', [_w(("$(x)", "double", 0))]),
    ("escaped backticks unquoted", "\\`x\\`", [_w(("`x`", "none", 0))]),
    ("arithmetic", "$((1+2))", [_w(("$((1+2))", "none", 0))]),
    ("dollar paren inside arithmetic", "$((1+$(x)))", [_w(("$((1+$(x)))", "none", 1))]),
    ("single-quoted body flag", "-f body='a`x`b'", [_w(("-f", "none", 0)), _w(("body=", "none", 0),
                                                                              ("a`x`b", "single", 0))]),
    ("glued double flag", '--flag="a$(x)"', [_w(("--flag=", "none", 0), ("a$(x)", "double", 1))]),
    ("apostrophe in double", "\"a'b\"", [_w(("a'b", "double", 0))]),
    ("ansi-c escaped quote", "$'\\''", [_w(("'", "ansi-c", 0))]),
    ("apostrophe in a comment", "x # don't", [_w(("x", "none", 0)), ("#", "# don't")]),
    ("hash inside a word", "a#b", [_w(("a#b", "none", 0))]),
    ("quoted paren in a span", '$(echo ")")', [_w(('$(echo ")")', "none", 1))]),
    ("nested span", "$(a $(b))", [_w(("$(a $(b))", "none", 1))]),
    ("backtick inside a span", "$(echo `x`)", [_w(("$(echo `x`)", "none", 1))]),
    ("continuation between $ and (", "$\\\n(x)", [_w(("$\\\n(x)", "none", 1))]),
    ("subshell inside a span", "$( (a) )", [_w(("$( (a) )", "none", 1))]),
    # reforge pass 1
    ("backtick inside arithmetic (S9)", "$((1+`cat n`))", [_w(("$((1+`cat n`))", "none", 1))]),
    ("escaped dollar paren inside arithmetic (S12)", "$((1+\\$(x)))", [_w(("$((1+\\$(x)))", "none", 0))]),
    ("variable inside a span (S1)", '"$(echo $A)" $(b "${C}")', [
        _w(("$(echo $A)", "double", 1, "A")), _w(("$(b \"${C}\")", "none", 1, "C"))]),
    ("variable inside a backtick span (S1)", "`echo $A '$B'`", [_w(("`echo $A '$B'`", "none", 1, "A"))]),
    # bash un-escapes `\$` in a backtick body before running it, so $A is live
    ("un-escaped variable inside a backtick span", "`echo \\$A`", [_w(("`echo \\$A`", "none", 1, "A"))]),
    ("here-string (S3)", 'gh x --body "$(a)" <<<yes', [
        _w(("gh", "none", 0)), _w(("x", "none", 0)), _w(("--body", "none", 0)), _w(("$(a)", "double", 1)),
        ("op", "<<<"), _w(("yes", "none", 0))]),
    ("case not in a span", "case x in a) b;; esac", [
        _w(("case", "none", 0)), _w(("x", "none", 0)), _w(("in", "none", 0)), _w(("a", "none", 0)),
        ("op", ")"), _w(("b", "none", 0)), ("op", ";;"), _w(("esac", "none", 0))]),
]

OUT_OF_DOMAIN = [
    ("case inside a span", "$(case x in a) b;; esac)"),
    ("heredoc inside a span", "$(cat <<EOF\nx\nEOF\n)"),
    ("brace with a quote", '${A:-"x"}'),
    ("brace with whitespace", "${A:- x}"),
    ("locale string", '$"x"'),
    ("input process substitution", "cat <(true)"),
    ("output process substitution", "tee >(cat)"),
    ("unbalanced dollar paren", "$(a"),
    ("unbalanced backtick", "`a"),
    ("unbalanced arithmetic", "$((1+2)"),
    ("unbalanced brace", "${A"),
    ("unterminated single quote", "'a"),
    ("unterminated double quote", '"a'),
    ("unterminated ansi-c quote", "$'a"),
    ("a quote inside arithmetic", "$(('1'+2))"),
    ("quoted <<EOF", "echo '<<EOF'\nx\nEOF"),
    ("commented <<EOF", "echo x # <<EOF\ny\nEOF"),
    # reforge pass 1 S13: the domain holds inside a backtick body, and across
    # a line continuation
    ("process substitution inside backticks", "`cat <(printf x)`"),
    ("case inside backticks", "`case x in a) b;; esac`"),
    ("heredoc inside backticks", "`cat <<EOF\nx\nEOF\n`"),
    ("process substitution split by a continuation", "cat <\\\n(printf x)"),
    # S3: a here-string the heredoc regex misreads, with a line after it
    # that `mask_heredoc_bodies` may have hidden
    ("here-string followed by a line", "cat <<<EOF\necho $A\nEOF"),
]


class WordsLexerTable(unittest.TestCase):
    def test_every_row(self):
        for name, command, expected in LEXER_TABLE:
            with self.subTest(row=name):
                self.assertEqual(_summary(shell_parse.words(command)), expected)

    def test_every_out_of_domain_row_raises(self):
        for name, command in OUT_OF_DOMAIN:
            with self.subTest(row=name), self.assertRaises(shell_parse.NotOrdinary):
                shell_parse.words(command)

    def test_offsets(self):
        command = 'git commit -m "a $(b)" # c'
        tokens = shell_parse.words(command)
        self.assertEqual([(t.start, t.end) for t in tokens], [(0, 3), (4, 10), (11, 13), (14, 22), (23, 26)])
        self.assertEqual(tokens[3].substitutions, ((17, 21),))
        self.assertEqual(command[17:21], "$(b)")

    def test_a_heredoc_body_is_masked_first(self):
        command = "cat <<'EOF' > f\nit's `x`\nEOF\necho ok"
        tokens = shell_parse.words(command)
        self.assertFalse(any(isinstance(t, shell_parse.Word) and t.substitutions for t in tokens))
        self.assertIn("__HEREDOC_BODY__", [t.text for t in tokens if isinstance(t, shell_parse.Word)])


#: harmonic-forge#1898: (command, words_segments, strict_segments). The first
#: seven are issuecomment-7901143421's corpus (harmonic-forge#1894 and
#: harmonic-forge#1481 AC5); each hides a command from `command_segments`.
_MERGE = ["gh", "pr", "merge", "6", "-R", "o/rr", "--squash"]
STRICT_TABLE = [
    ("echo ${x:-;#}; git push",
     [["echo", "${x:-;#}"], ["git", "push"]],
     [["echo", "${x:-"], ["echo", "${x:-;#}"], ["git", "push"]]),
    ("echo $(git rev-parse HEAD)#; git push",
     [["echo", "$(git rev-parse HEAD)#"], ["git", "push"]],
     [["echo", "$"], ["git", "rev-parse", "HEAD"], ["echo", "$(git rev-parse HEAD)#"], ["git", "push"]]),
    ("echo $'\\' #' ; git push",
     [["echo", "' #"], ["git", "push"]],
     [["echo", "$\\"], ["echo", "' #"], ["git", "push"]]),
    ("gh issue close 1 -R o/rr --comment a#b; gh pr merge 6 -R o/rr --squash",
     [["gh", "issue", "close", "1", "-R", "o/rr", "--comment", "a#b"], _MERGE],
     [["gh", "issue", "close", "1", "-R", "o/rr", "--comment", "a"],
      ["gh", "issue", "close", "1", "-R", "o/rr", "--comment", "a#b"], _MERGE]),
    ("echo x#y; gh pr merge 6 -R o/rr --squash",
     [["echo", "x#y"], _MERGE],
     [["echo", "x"], ["echo", "x#y"], _MERGE]),
    ('echo ";" foo',
     [["echo", ";", "foo"]],
     [["echo"], ["foo"], ["echo", ";", "foo"]]),
    ("echo '&&' bar | cat",
     [["echo", "&&", "bar"], ["cat"]],
     [["echo"], ["bar"], ["cat"], ["echo", "&&", "bar"]]),
    ("eval true ';' gh issue close 7 -R o/r",
     [["eval", "true", ";", "gh", "issue", "close", "7", "-R", "o/r"]],
     [["eval", "true"], ["gh", "issue", "close", "7", "-R", "o/r"],
      ["eval", "true", ";", "gh", "issue", "close", "7", "-R", "o/r"]]),
    ("git status && git log -1",
     [["git", "status"], ["git", "log", "-1"]],
     [["git", "status"], ["git", "log", "-1"]]),
]


class StrictSegmentsTable(unittest.TestCase):
    """harmonic-forge#1898: the `words` reading next to main's, deduped."""

    def test_words_segments(self):
        for command, expected, _ in STRICT_TABLE:
            with self.subTest(command=command):
                self.assertEqual(shell_parse.words_segments(command), expected)

    def test_strict_segments(self):
        for command, _, expected in STRICT_TABLE:
            with self.subTest(command=command):
                self.assertEqual(shell_parse.strict_segments(command), expected)

    def test_main_reading_comes_first(self):
        for command, _, _ in STRICT_TABLE:
            with self.subTest(command=command):
                base = shell_parse.command_segments(command)
                self.assertEqual(shell_parse.strict_segments(command)[:len(base)], base)

    def test_hidden_merge_and_push_are_seen(self):
        self.assertIn(_MERGE, shell_parse.strict_segments(STRICT_TABLE[3][0]))
        self.assertIn(_MERGE, shell_parse.strict_segments(STRICT_TABLE[4][0]))
        for command, _, _ in STRICT_TABLE[:3]:
            with self.subTest(command=command):
                self.assertIn(["git", "push"], shell_parse.strict_segments(command))

    def test_not_ordinary_returns_main_reading(self):
        command = 'echo $"loc"; gh pr merge 6 -R o/rr --squash'
        with self.assertRaises(shell_parse.NotOrdinary):
            shell_parse.words(command)
        self.assertIsNone(shell_parse.words_segments(command))
        self.assertEqual(shell_parse.strict_segments(command), shell_parse.command_segments(command))
        self.assertEqual(shell_parse.strict_segments('echo $"loc"'), [["echo", "$loc"]])

    def test_shlex_value_error_propagates(self):
        with self.assertRaises(ValueError):
            shell_parse.strict_segments("echo 'unterminated")

    def test_a_redirect_stays_in_its_segment(self):
        self.assertEqual(shell_parse.words_segments("a >b # c\nd"), [["a", ">", "b"], ["d"]])

    def test_twenty_thousand_segments_under_a_second(self):
        # Distinct segments, so a list-membership dedupe would be quadratic.
        command = "".join(f"true {i};" for i in range(20000))
        start = time.perf_counter()
        result = shell_parse.strict_segments(command)
        self.assertLess(time.perf_counter() - start, 1.0)
        self.assertEqual(len(result), 20000)



from gh_argv_adapters import UNREADABLE_GH_TRIGGER as _SITE1  # noqa: E402

# harmonic-forge#2016 amendment 2: the shared gh trigger, as the helper's callers pass it.


class RawTriggerAskTests(unittest.TestCase):
    """harmonic-forge#2016: the parse-failure trigger search (no decision)."""

    def test_raw_trigger_ask_returns_reason(self):
        command = 'gh issue close 5 -R o/r; echo "unterminated'
        with self.assertRaises(ValueError):
            shell_parse.command_segments(command)
        self.assertEqual(shell_parse.raw_trigger_ask(command, _SITE1, "why"), "why")

    def test_raw_trigger_ask_needs_trigger(self):
        command = 'echo "unterminated'
        with self.assertRaises(ValueError):
            shell_parse.command_segments(command)
        self.assertIsNone(shell_parse.raw_trigger_ask(command, _SITE1, "why"))
        self.assertIsNone(shell_parse.raw_trigger_ask(None, _SITE1, "why"))  # type: ignore[arg-type]

    def test_raw_trigger_ask_ignores_quoting(self):
        for command in ("gh issue 'close' 5 -R o/r; echo \"x",
                        "gh api -X PATCH repos/o/r/issues/5 -f state='closed'; echo \"x",
                        'gh issue "cl""ose" 5; echo "x',
                        'gh pr \\\n merge 7; echo "x',
                        # Amendment 2: a split gh word bash runs as gh is seen only
                        # in the quote-deleted text.
                        'g"h" issue close 5 -R o/r\necho "x',
                        "'g'h issue close 5 -R o/r\necho \"x",
                        'g\\h issue close 5 -R o/r\necho "x'):
            with self.subTest(command=command):
                self.assertEqual(shell_parse.raw_trigger_ask(command, _SITE1, "why"), "why")

    def test_a_backslash_newline_bash_does_not_continue_cannot_glue_gh(self):
        # Reforge pass 1 survivor 1: bash runs gh on line 2 of each.
        for command in ("echo x\\\\\ngh issue close 5 -R o/r --comment $'won\\'t'",
                        ": # note\\\ngh pr merge 7 -R o/r\necho \"x"):
            with self.subTest(command=command):
                self.assertEqual(shell_parse.raw_trigger_ask(command, _SITE1, "why"), "why")

    def test_ansi_c_and_locale_quoting_cannot_split_gh(self):
        # Reforge pass 1 survivor 2: `$'...'`/`$"..."` quoting, not RR1's expansion.
        for command in ("g$'h' issue close 5 -R o/r\necho \"x",
                        "g$''h issue close 5 -R o/r\necho \"x",
                        'g$"h" pr merge 7 -R o/r\necho "x',
                        "g$'h' api -X PATCH repos/o/r/issues/5 -f state=closed\necho \"x"):
            with self.subTest(command=command):
                self.assertEqual(shell_parse.raw_trigger_ask(command, _SITE1, "why"), "why")

    def test_deleting_dollar_does_not_trigger_on_a_non_gh_word(self):
        for command in ('echo $ghost "x', 'python3 tools/gh/x.py "x', 'ghq get x "y'):
            with self.subTest(command=command):
                self.assertIsNone(shell_parse.raw_trigger_ask(command, _SITE1, "why"))


if __name__ == "__main__":
    unittest.main()
