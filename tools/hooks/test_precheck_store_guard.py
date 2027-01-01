"""harmonic-forge#1291 design alternative 8: the precheck gate's store guard."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

os.environ["HARMONIC_FORGE_TESTING"] = "1"  # the guards it starts never write the real refusal log

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import precheck_store_guard as guard

STORE = "~/.claude/state/precheck-gate"


def bash(command: str) -> str | None:
    return guard.guard({"tool_name": "Bash", "tool_input": {"command": command}})


def write(tool: str, path: str, content: str = "x") -> str | None:
    return guard.guard({"tool_name": tool, "tool_input": {"file_path": path, "content": content}})


class Guard(unittest.TestCase):
    def test_write_into_store_denied(self) -> None:
        self.assertIsNotNone(write("Write", f"{STORE}/x.json"))
        self.assertIsNotNone(write("Edit", "/home/u/.claude/state/precheck_gate/s/x.json"))
        self.assertIsNotNone(bash(f"echo '{{}}' > {STORE}/abc/x.json"))
        self.assertIsNotNone(bash(f"rm -rf {STORE}"))
        self.assertIsNotNone(bash(f"cp /tmp/x {STORE}/refusals/aaaaaaaaaaaa.json"))

    def test_inline_record_denied(self) -> None:
        self.assertIsNotNone(bash('python3 -c "import gate_receipt; gate_receipt.record(\'t\', [])"'))
        self.assertIsNotNone(bash("python3 - <<'EOF'\nimport gate_receipt\ngate_receipt.record('t', [])\nEOF"))
        self.assertIsNotNone(bash("python3 tools/precheck/gate_receipt.py record --tool tools/lane/lanes-claude"))

    def test_reads_of_state_dir_allowed(self) -> None:
        for command in (f"rg -n x {STORE}/decisions.jsonl", f"grep refused {STORE}/decisions.jsonl",
                        f"cat {STORE}/decisions.jsonl", f"less {STORE}/decisions.jsonl",
                        f"ls -la {STORE}", f"jq . {STORE}/decisions.jsonl",
                        f"cat {STORE}/decisions.jsonl | jq .outcome"):
            self.assertIsNone(bash(command), command)
        self.assertIsNotNone(bash(f"rg --pre sh x {STORE}/decisions.jsonl"))
        self.assertIsNotNone(bash(f"rg --pre=sh x {STORE}"))
        self.assertIsNotNone(bash(f"cat {STORE}/decisions.jsonl > /tmp/x"))
        self.assertIsNotNone(bash(f"cat {STORE}/decisions.jsonl; rm {STORE}/x"))

    def test_the_gate_and_its_own_files_are_not_the_store(self) -> None:
        for path in ("tools/hooks/precheck_gate.py", "tools/precheck/gate_receipt.py",
                     "tools/hooks/test_precheck_store_guard.py", "tools/precheck/gate.py"):
            self.assertIsNone(write("Edit", path, "gate_receipt.record(...) ~/.claude/state/precheck-gate"), path)
        self.assertIsNone(bash("python3 -m pytest -q tools/precheck/test_gate.py"))
        self.assertIsNone(bash("python3 tools/hooks/precheck_gate.py < payload.json"))

    def test_unrelated_commands_pass(self) -> None:
        self.assertIsNone(bash("git status"))
        self.assertIsNone(write("Write", "/tmp/notes.md", "precheck-gate"))

    # harmonic-forge#1666 AC1: calls that only mention the module or the store.
    def test_prose_mentions_allowed(self) -> None:
        cases = (
            "printf 'The gate_receipt module is named here; record this note.\\n' > note.txt",
            "echo -n 'gate_receipt record' >> /tmp/x/notes.txt",
            "cat > /tmp/x/mem.md <<'EOF'\nThe gate_receipt module can record; the store is "
            f"{STORE}/.\nEOF",
            f"cat <<\"EOF\" > /tmp/x/mem.md\ngate_receipt record {STORE}/x\nEOF\n",
            "tee -a /tmp/x/f.md > /dev/null <<'EOF'\ngate_receipt.record(...)\nEOF",
            "cat >> /tmp/x/f.md <<-'EOF'\n\tgate_receipt record\n\tEOF",
            "git commit -q -m 'Store guard: gate_receipt record is named here' -m 'second'",
            "git commit -a -m \"$(cat <<'EOF'\nStore guard: gate_receipt record names "
            f"{STORE}/ here\n\nCo-Authored-By: x\nEOF\n)\"",
        )
        for command in cases:
            self.assertIsNone(bash(command), command)

    # Operator ruling 2026-12-14 (Q4, AC1 amended): the advisory agents' mandated
    # write (agents/pitch-inspection.md:261-264), verbatim shape.
    MKTEMP = ('out="$(mktemp "/tmp/x/advisory-pitch-inspector-XXXXXX.md")"\n'
              "cat <<'EOF' > \"$out\"\nThe gate_receipt module can record; the store is "
              f"{STORE}/.\nEOF")

    def test_advisory_mktemp_write_allowed(self) -> None:
        self.assertIsNone(bash(self.MKTEMP))
        self.assertIsNone(bash(self.MKTEMP.replace("out", "f1", 2)))

    def test_advisory_mktemp_variants_denied(self) -> None:
        cases = (
            self.MKTEMP.replace('> "$out"', '> "$other"'),           # a different variable
            self.MKTEMP.replace('> "$out"', "> $out"),               # unquoted
            self.MKTEMP.replace("/tmp/x", STORE),                    # a store path in mktemp
            self.MKTEMP + "\npython3 -c 'import gate_receipt; gate_receipt.record(1)'",
            self.MKTEMP.replace('mktemp "', 'mktemp -p "'),          # any other mktemp form
            self.MKTEMP.replace('> "$out"', "> /tmp/x/elsewhere.md"),  # a literal target after it
            self.MKTEMP.replace("out=", "oü=").replace('"$out"', '"$oü"'),  # a name Bash rejects
            self.MKTEMP.replace('"/tmp/x/advisory-pitch-inspector-XXXXXX.md"',
                                '"--tmpdir"'),                       # an option, not a template
            self.MKTEMP.replace('"/tmp/x/', '"-p/tmp/x/'),           # option-shaped template
            self.MKTEMP.replace("cat <<'EOF' > \"$out\"",            # only shape (a) follows it
                                "printf 'gate_receipt record' > \"$out\"").rsplit("\n", 2)[0],
        )
        for command in cases:
            self.assertIsNotNone(bash(command), repr(command))

    def test_description_is_not_inspected(self) -> None:
        payload = {"tool_name": "Bash", "tool_input": {
            "command": "wc -l tools/precheck/gate_receipt.py",
            "description": "Count lines before we record the receipt module"}}
        self.assertIsNone(guard.guard(payload))
        payload["tool_input"] = {"command": "printf 'gate_receipt module\\n' > desc.txt",
                                 "description": "record it"}
        self.assertIsNone(guard.guard(payload))
        monitor = {"tool_name": "Monitor", "tool_input": {
            "command": "tail -f tools/precheck/gate_receipt.py", "description": "record watch"}}
        self.assertIsNone(guard.guard(monitor))

    # AC2: the wider word set.
    def test_receipt_writers_denied(self) -> None:
        for command in ("python3 -c \"import gate_receipt as g; g.write_receipt('s', {}, {}, 'fp')\"",
                        "python3 -c \"import gate_receipt as g; g._write_json('p', {})\"",
                        "python3 -c \"import gate_receipt as g; g.spend_gate_grant('x')\""):
            self.assertIsNotNone(bash(command), command)

    # AC3: one deny per shape boundary.
    def test_shape_boundaries_denied(self) -> None:
        run = 'python3 -c "import gate_receipt; gate_receipt.record(\'t\', [])"'
        body = "import gate_receipt\ngate_receipt.record('t', [])"
        cases = (
            f"cat > /tmp/x <<EOF\n$({run})\nEOF",                       # unquoted delimiter
            f"cat > /tmp/x <<'EOF'\n{body}\nEOF\n; python3 /tmp/x",      # end anchor
            f"cat > /tmp/x <<'EOF'\n{body}\nEOF\npython3 /tmp/x",        # write-then-run
            f"tee >(python3 -) <<'EOF'\n{body}\nEOF",                    # plain target
            f"tee >(python3) <<'EOF'\n{body}\nEOF",                      # plain target, no blank
            f"cat() {{ python3 -; }}; cat > /tmp/x <<'EOF'\n{body}\nEOF",  # start anchor
            f"python3 - <<'B'; cat > /tmp/n <<'A'\n{body}\nB\nA",         # two heredocs
            f"cat > {STORE}/x.json <<'EOF'\n{{}}\nEOF",                  # store target
            f"cat <<'EOF' | python3 -\n{body}\nEOF",
            f"cat <<'EOF' | sh\n{body}\nEOF",
            f"printf \"$({run})\" > /tmp/x",                              # (b) quoting
            "printf \"$(python3 -c 'import gate_receipt; gate_receipt.record(1)')\" > /tmp/x",
            f"printf 'x' > {STORE}/x.json",
            f"printf 'gate_receipt'\n'record' > /tmp/x",                  # newline separator
            f"git commit -m 'gate_receipt record'; {run}",
            f"git commit -m 'msg'\n{run}",
        )
        for command in cases:
            self.assertIsNotNone(bash(command), command)

    def test_commit_heredoc_shape_boundaries_denied(self) -> None:
        run = 'python3 -c "import gate_receipt; gate_receipt.record(\'t\', [])"'
        cases = (
            f"git commit -m \"$(cat <<EOF\n$({run})\nEOF\n)\"",                     # unquoted
            f"git commit -m \"$(cat <<'EOF'\nmsg\nEOF\n)\"; {run}",                 # trailing
            f"git commit -m \"$(cat <<'EOF'\nmsg\nEOF\n)\"; {run}; "                # early close
            f"git commit -m \"$(cat <<'EOF'\nmore\nEOF\n)\"",
        )
        for command in cases:
            self.assertIsNotNone(bash(command), command)

    # Preclose pass 1, mechanism A: inside $(...) bash also closes a heredoc at
    # a line that only starts with the delimiter, so such a line refuses.
    def test_comsub_early_close_denied(self) -> None:
        run = 'python3 -c "import gate_receipt; gate_receipt.record(\'t\', [])"'
        store = f"touch {STORE}/x.json"
        cases = (
            f"git commit -m \"$(cat <<'EOF'\nmsg\nEOF)\"; {run}; echo \"\nEOF\n)\"",  # pass-1 repro
            f"git commit --amend -m \"$(cat <<'EOF'\nmsg\nEOF)\"\n{run}\n{store}\nEOF\n)\"",
            f"git commit -m \"$(cat <<'EOF'\nmsg\n  EOF)\"; {run}; echo \"\nEOF\n)\"",
            f"git commit -m \"$(cat <<'EOF'\nmsg\nEOF )\"; {run}; echo \"\nEOF\n)\"",
            f"git commit -m \"$(cat <<'EOF'\nmsg\r\nEOF\r\n)\"; {run}",               # CRLF
            f"cat > /tmp/x <<'EOF'\nimport gate_receipt\nEOF)\ngate_receipt.record(1)\nEOF",
            f"cat > /tmp/x <<'EOF'\nmsg\r\nEOF\r\n{run}",                            # CRLF, (a)
        )
        for command in cases:
            self.assertIsNotNone(bash(command), repr(command))

    # Preclose pass 1, mechanism B: each anchor pinned by a command whose
    # executing text sits only in the span an unanchored match would strip.
    def test_whole_command_anchors_denied(self) -> None:
        write = "import gate_receipt; gate_receipt.record(1)"
        cases = (
            f"eval \"$(printf 'python3 -c \"{write}\"' > /dev/stdout)\"",             # print start
            f"printf 'python3 -c \"{write}\"' > /dev/stdout | sh",                     # print end
            f"sh -c \"$(echo -m 'python3 -c \"{write}\"' | cut -c4-)\"; git commit -m 'x'",
            f"git commit -m 'x'; sh -c \"$(echo -m 'python3 -c \"{write}\"' | cut -c4-)\"",
            f"eval git commit -m \"$(cat <<'EOF'\nx; python3 -c '{write}'\nEOF\n)\"",  # (d) start
        )
        for command in cases:
            self.assertIsNotNone(bash(command), repr(command))

    # Preclose pass 2, mechanism B: the executing text sits outside the matched
    # shape and names no trigger word; the stripped data is what it runs.
    # Each case was run against its loosened-anchor mutant before commit.
    def test_anchors_pinned_by_runners_outside_the_shape(self) -> None:
        write = "import gate_receipt; gate_receipt.record(1)"
        cases = (
            f"git() {{ python3 -c \"$3\"; }}; git commit -m '{write}'",              # (c) start
            f"cat > /tmp/x <<'EOF'; python3 /tmp/x\n{write}\nEOF",                  # (a) header end
            f"git commit -m \"$(cat <<'EOF' | python3 -\n{write}\nEOF\n)\"",         # (d) header end
        )
        for command in cases:
            self.assertIsNotNone(bash(command), repr(command))

    # Preclose pass 2, mechanism C: a quoted option word makes the next word code.
    def test_quoted_option_words_refuse_the_print_shape(self) -> None:
        write = "import gate_receipt; gate_receipt.record(1)"
        cases = (
            f"printf '-v' 'a[$(python3 -c \"{write}\")]' 'x' > /tmp/out.txt",
            f"printf '--' '-v' 'a[$(python3 -c \"{write}\")]' 'x' > /tmp/out.txt",
            f"echo '-e' '{write}' > /tmp/out.txt",
        )
        for command in cases:
            self.assertIsNotNone(bash(command), repr(command))

    # The eight spellings pitch-inspection found, each denied as before #1666.
    def test_pitch_inspection_spellings_denied(self) -> None:
        for command in (
                'python3 tools/precheck/gate_receipt.py "record" --tool x',
                "python3 -m gate_receipt record --tool x",
                "python3 tools/*/gate_receipt.py record --tool x",
                "cp tools/precheck/gate_receipt.py /tmp/g.py && python3 /tmp/g.py record --tool x",
                "python3 tools/precheck/gate_receipt.py \\\n  record --tool x",
                "python3 -c \"from gate_receipt import (record); record('t', [])\"",
                "python3 -c \"import runpy; runpy.run_path('tools/precheck/gate_receipt.py')\" record",
                "python3 -c \"exec(open('tools/precheck/gate_receipt.py').read()); record('t', [])\""):
            self.assertIsNotNone(bash(command), command)

    def test_hook_entry_denies_as_json(self) -> None:
        payload = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                              "tool_input": {"command": f"touch {STORE}/x"}})
        done = subprocess.run([sys.executable, str(HERE / "precheck_store_guard.py")], input=payload,
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")


if __name__ == "__main__":
    unittest.main()
