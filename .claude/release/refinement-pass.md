the tag and the milestone close are already done, so nothing here can
hold the release. One pass measures the corpus and proposes reductions
and justified adoptions, so the measures trend to zero. The
`corpus-review` skill makes the decision list in item 4. Ask for its lines,
`SCAN F open-issues: <reason>` and `SCAN H open-issues: <reason>`, with the
others in {{step:Milestone empty}}:
1. Once the tag is on `origin`, and before the scans, run the thread
   collector in the background and wait for it to finish:
   `systemctl --user start forge-thread-extract.service`. The review counts
   a check that caught nothing only when the collector ran after the tag. It
   goes before the scans because it takes about 11 minutes, and a snapshot
   is stale after 15. It exits 1 when any one repo failed, and the end of
   `~/Harmonic_Projects/logs/forge-thread-extract.log` names those repos. Go
   on either way: if a reviewed repo is among them, report its numbers as
   the review gives them, `unavailable` or partial.

   Then, under the operator's `SCAN F open-issues` line, run exactly one
   unprojected scan:
   `python3 tools/gh/bounded_scan.py --repo F --scope open-issues`. Then
   the same with `--repo H`, under the H line. Each prints its snapshot's
   path; the issues are in `pages[].items[]`. If the snapshot's `truncated`
   is true or it holds no items, stop this pass and ask the operator.
   The F snapshot is the one {{step:Open the next release}} reads.
2. Directly after the scans, because a snapshot is stale after 15 minutes,
   run in the forge checkout
   `mise run release-review -- --to v{{version}}.0 --repo <forge checkout> --repo <hrse checkout>`.
   Each checkout is that repo's main checkout, on `main` and fast-forwarded
   to `origin/main`, never the release worktree: its branch is deleted
   later, and the next review could then not find the commit. The command
   writes `ledger.json` and `diff.json` (harmonic-forge#1788) into
   `~/Harmonic_Projects/reports/release-reviews/forge-v{{version}}.0/`. Exit
   1 names the condition to fix first; then run it again. A refusal that
   says no earlier ledger covers a further repo means its starting commit is
   not recorded yet: put a ledger that names it in a folder of its own under
   `release-reviews/`, as the message says. Then copy the F snapshot into
   the review's folder, because the next scan overwrites it in place. This
   command line is for a forge release: an hrse release names hrse first
   (vitalharmony/hrse#2777).
3. Compute the eight measures, each net of the operator's keep rulings, and
   write them into the report below:
   duplicate issues; milestone inversions, from native `blocked_by`
   edges; held issues in the **next** release (the closing one is
   empty); issues in the next release with no posted handoff; `Later`
   items older than 3 releases (on forge's first close, report age in
   days, since no earlier tag exists); near-duplicate directive
   sections; restated rules,
   `python3 tools/rules/query_rules.py --duplicates`; and memory
   DUP/FOLD counts, `python3 tools/memory/memory_triage.py --counts`.
   List contradictions and stale text as proposals, never as counts.
4. Write a short report next to the ledger. Then follow
   `skills/corpus-review/SKILL.md` on the review's folder: its judges and
   its synthesis agent make the numbered decision list you give the
   operator in chat, at most 10 decisions and one routine list, in this
   order:
   - **Rises first.** Each row in `rose` in `diff.json`: the number, its
     change, the files behind it, and one proposed fix that fits
     harmonic-forge#2275's refactoring cap. The operator fixes it or accepts
     it with a reason, recorded as that row's `last_decision` in
     `ledger.json` with `python3 tools/release_review/cuts.py settle`. **A
     second rise in a row** (`rises_in_a_row` of 2 or more) needs one of the
     two before the next release closes: file the fix into the next release's
     milestone, or record the acceptance in this pass.
   - **Quiet checks.** Each check in `quiet` caught nothing in three
     releases: the operator keeps it or drops it.
   - **The rest**, any of the eight measures that rose since the last close
     first. Allowed proposals: close as duplicate, fold, cut, the smallest
     milestone move that fixes an inversion, merge directive text, or
     adopt; at most 10 reductions.

   Report `failed_first_time` and `bugs_filed` with the words "a signal, not
   proof", and say that a bug with no comments is not counted. A number that
   is `unavailable` is reported with its reason, never as zero. A repo's
   first review only records the starting point, and reports no rise. The
   pass's results go into neither the release notes nor the board; the
   publish in {{step:Next milestone}} is separate.

A pass skipped here may run later. It needs new `SCAN` lines and new scans,
because the command refuses an old snapshot, and it is reported as "late".
