---
name: split-file
description: "Split a source file that has grown too big into smaller files, or decide to keep it whole, with proof that nothing but the place of the code changed. Use when a file passes the size threshold, when a handoff says to split or move code, or when one or more functions move to another file. Do NOT use for a change of behavior, or for a rename with no move."
---

# Split a file (harmonic-forge#2286)

Every repo shares this skill. Each repo supplies its own test command and its own
path-keyed checks (scans, hooks and lists that name files by path). The tools are for
Python. Frontend code follows the same steps with its own tools.

The two tools are run from the root of the repo being changed:

```
python3 ~/harmonic-forge/tools/refactor/tied_to.py FILE
python3 ~/harmonic-forge/tools/refactor/check_move.py BASE HEAD
```

## Who does what

| Role | Part |
|---|---|
| Lane 1 | Writes the verdict and the plan (steps 1 to 4) |
| Operator | Approves the plan (step 5) |
| Lane 2 | Moves the code and proves each move (steps 3 and 6 to 10) |
| Lane 3 | Reruns the deliberate breaks |

The same step failing twice stops Lane 2, which reports to Lane 1.

## Short form: a few functions move

One move-only commit, and its move proof. Nothing else below is needed.

## Full form: a file is split

1. **Verdict:** split, keep whole, or not yet.
   - Keep whole if the file does one job, however long it is.
   - Keep whole if its pieces would have to be read together to understand any of them.
   - Not yet if an open branch changes the same code.
   - Not yet if the behavior cannot be tested first.

   For "keep whole", the reason becomes the file's `Size analysis:` line, and the work
   ends here.
2. **Everything tied to the file.** Run `tied_to.py`, and read what it says it cannot see.
   Check the registries' and docs' line citations of the file now: some may already be wrong.
3. **One deliberate break per job and per guard.** Break it, see a test fail, put it back.
   A break that no test catches needs a test before any move.
4. **The plan, as one table:** each new file, its job in one sentence, its estimated size,
   and the order of the moves. Under it, say what stays and which old names stay. A job
   that needs the word "and" is regrouped before the operator sees the plan. The smallest
   helpers move first, because a new file may not import from the file its code came from.
5. **The operator approves the plan.**
6. **A huge function is cut up in place first,** one commit per piece, with the old and the
   new output compared. These commits are not marked.
7. **One move-only commit per new file.** Protection by a regex goes in an unmarked commit
   before the first move, once: one pattern that covers `name` and `name_<part>`. What a move
   makes stale is updated in an unmarked commit right after it: test patches, imports the old
   file no longer uses, registries, baselines, line citations and generated docs. For the
   patches, list every replacement of each moved name on the old module, those made through a
   loop or an alias too, and re-aim each one that a moved function reads.
8. **After each move:** the move proof on the marked commit, then the tests after its
   follow-up commit.
9. **At the end:** every break from step 3 again, and the full test suite.
10. **Then** the callers are updated and the old names removed, in unmarked commits.

## A move-only commit

Its message has this line, on a line of its own:

```
Move-only: yes
```

It holds the moved code, the imports both files need, and the old names imported back into
the old file. It may also add the new path to a protection list beside the old one, which is
listed for the reader. Leave test edits and dropped imports to the commit after it. The check
refuses a dropped import, and it accepts a re-aimed patch only when it can follow the name to
one module and moved code there reads it; if the name itself moved, no code left in the old
file may use it. In the first real split it refused nine of ten commits that made both kinds
of edit.

- `check_move.py` alone runs the plain proof: the moved code is identical, patches and
  protection lists changed only as above, and lost comments are listed.
- `move_only.py` checks every marked commit of the branch. It also refuses a top-level
  statement that moved or changed, a name that now means something else, and any new code.
  In harmonic-forge, `mise run precheck` and `mise run local-check` run it. In another repo:
  `python3 ~/harmonic-forge/tools/refactor/move_only.py`.

A lost comment never fails. Put it back, or say why it went.

## Four traps

- **Call-time imports.** An import inside a function fails only when the function runs, so
  the file loads and the break shows up later.
- **A "must not contain" test.** One that reads the old file's source keeps passing after the
  code it guards has moved. Point it at the new file too.
- **Hidden patches.** A patch through an alias, an f-string or a loop keeps replacing the name
  in the old file, where the moved code no longer looks.
- **A new file a scan cannot see.** A path-keyed scan reads tracked files, so run `git add`
  on the new file before trusting a clean result.
