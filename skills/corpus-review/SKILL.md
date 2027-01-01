---
name: corpus-review
description: "Judge a finished release review: turn its diff.json into a short, checked decision list for the operator (phases 3 to 5 of the release-close review). Use when the release skill's refinement step asks for the decision list, or when the operator types it on a review folder. Do NOT use to run the measurements, which are `mise run release-review`, or to file issues."
disable-model-invocation: true
---

# Corpus review (harmonic-forge#1789)

Phases 0 to 2 are `mise run release-review`: the range, the preflight, the measurements, and
`ledger.json` and `diff.json` in one review folder. This skill is phases 3 to 5. It runs no
scan, no count and no gated command, and it files nothing: it proposes, and Lane 1 files.

`<review>` below is that folder, and `<work>` is a new folder outside every checkout. Run the
commands from the harmonic-forge checkout.

## Caps

| What | At most |
|---|---|
| judge agents | 5 |
| synthesis agent | 1 |
| cross-family call | 1 |
| modules | 2 |
| decisions | 10 |

The commands refuse a number above its cap. A refusal is an answer: never split a run to get
around one.

## Phase 3: judge

1. Write the tools and commands this session was refused to `<work>/denied.txt`, one per line.
   An empty file is fine.
2. Choose the modules, none to two. `memory` triages memory notes for promotion and checks the
   index budget. `harness` sorts the rules that only prose enforces. Ask the operator only if the
   request names none and the choice is unclear.
3. Build the briefs:
   `python3 tools/release_review/judge.py briefs --folder <review> --denied <work>/denied.txt --out <work>/briefs`,
   with `--module <name>` once per module. If it says there is no brief, stop here and say so:
   a repo's first review only records its starting point.
4. Start one agent per brief, all at once. Each gets the text of its brief and nothing else. It
   returns keep, fix, adopt, borrow or retire for each row, with a file and line.

## Phase 4: synthesize

1. Start one agent with every judge's answer. It settles each conflict against a file and line
   that it reads, and lists what it settled. It returns a JSON list, one item per proposal:
   `id`, `repo` (`owner/name` or `host`), `change` (one line), `signal` (the measured number, or
   null), `verdict`, `when`, `recommendation`, and `routine` (true or false). `id` and `repo` are
   copied exactly from the brief. `decide` checks only their form, because a memory note or an
   adoption has no row to match: one that matches nothing counts as never declined and is asked
   again. Check each printed id against the briefs before you show the list.
2. `when` is `NOW` or `DEFERRED`. An item that is not marked `NOW` is `DEFERRED`. A deferred item
   names the numbered release it belongs to in its recommendation, never `Later` (R-0485).
3. `routine` is only for an item the operator would approve without reading it.
4. Save the list as `<work>/items.json`, and print the decisions:
   `python3 tools/release_review/judge.py decide --folder <review> --items <work>/items.json`.
   It puts rises first, holds everything past the tenth on one line, and drops what the operator
   already declined.

## Phase 5: one outside read

One call, on a copy of the final list with every person, client, company and private path taken
out.

1. Build its brief with `python3 tools/lane/build_cross_family_brief.py`. It needs `--artifact`,
   `--intent`, `--question`, at least one `--assumption`, at least one `--evidence`, and `--out`.
2. Call it in the background:
   `~/harmonic-forge/tools/lane/cross_family_call.sh --caller claude --families 2 --posture verify --brief <brief> --cwd <forge checkout> --model astra --out <work>/outside.jsonl`.
3. Run each finding's reproduction yourself. Write the findings as a JSON list, each with its
   `repro` (`command`, `reproduced`, `exit_status`, `ran_at_sha`) and its `threat`
   (`good-faith` or `hostile-author`). The outside review returns neither. Write one entry for
   each outside finding and one for each refuted assumption, even when two describe the same thing:
   a list with fewer entries is refused.
4. `python3 tools/release_review/judge.py stop --findings <file> --round 1 --envelope <work>/outside.jsonl`.
   On `continue`, fix the list, check the fixes yourself as round 2, and run it again with
   `--round 2` and no `--envelope`. Never make a second call. Write its `stopped:` line in the
   review's report.

A call that failed, or that checked none of its assumptions, is refused, because it is not a round
without findings. Say in the report that the outside read did not happen.

## The operator's answers

Show the printed list, with its numbers changed to the session's own question numbers (R-0484).
Routine items are one question. Then record every answer in `<review>`:

| Answer | Command |
|---|---|
| Yes, on a row of the ledger | `python3 tools/release_review/cuts.py settle --folder <review> --id <id> --repo <repo> --verdict <v> --status open`, and `--status closed` once it is done |
| Yes, on a target with no row, such as a memory note | none now. If `cuts.md` lists it, it stays open: run `settle` with `--status closed` once it is done |
| Keep it as it is, on a row of the ledger or a target `cuts.md` lists | `settle` with `--verdict keep --status closed` |
| Keep it as it is, on any other target | none if `keep` was the proposal, otherwise the command for a no |
| No | `python3 tools/release_review/cuts.py decline --folder <review> --id <id> --repo <repo> --verdict <v> --change "<line>" --signal <n> --reason "<why>"` |
| No answer | the same with `lapse` in place of `decline` |
| "Reopen it" | `python3 tools/release_review/cuts.py reopen --folder <review> --id <id> --repo <repo>` |

Record answers one at a time, in one shell call joined by `&&`, and never while
`mise run release-review` is running. Then read `cuts.md`, beside the review folders, and check that every no is in it.

Leave `--signal` out when there is no number. A declined target comes back only when its signal
has doubled or the verdict is a different one. A decline in a second review, or of a
second verdict, is permanent, and only the operator's own word starts `reopen`. Running `decline`
again in the same review, for the same verdict, only corrects it: an option you leave out keeps its value. `cuts.md` lists what is not being done, and why,
for all reviews. `settle` refuses a review that is not its repo's newest, because the next review
does not read that one.

Name the rules and guards the review removed, not only what it added.
