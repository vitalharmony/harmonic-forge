the tag and the milestone close are already done, so nothing here can
hold the release. One pass measures the corpus and proposes reductions
and justified adoptions, so the measures trend to zero. Until the
follow-on skill ships it is this by-hand checklist. Ask for its line,
`SCAN F open-issues: <reason>`, with the others in {{step:Milestone empty}}:
1. Under the operator's `SCAN F open-issues` line, run exactly one
   unprojected scan:
   `python3 tools/gh/bounded_scan.py --repo F --scope open-issues`.
2. It prints the snapshot's path; the issues are in `pages[].items[]`. If
   the snapshot's `truncated` is true or it holds no items, stop this pass and ask the operator. The scan
   overwrites that snapshot in place, so copy it into
   `~/Harmonic_Projects/reports/release-reviews/forge-v{{version}}.0/` (create
   the folder). Write `ledger.json` there in harmonic-forge#1788's
   shape: `{repo, sha, tag, boundary_kind, review date}`, then one row
   per measure.
3. Compute the eight measures, each net of the operator's keep rulings:
   duplicate issues; milestone inversions, from native `blocked_by`
   edges; held issues in the **next** release (the closing one is
   empty); issues in the next release with no posted handoff; `Later`
   items older than 3 releases (on forge's first close, report age in
   days, since no earlier tag exists); near-duplicate directive
   sections; restated rules,
   `python3 tools/rules/query_rules.py --duplicates`; and memory
   DUP/FOLD counts, `python3 tools/memory/memory_triage.py --counts`.
   List contradictions and stale text as proposals, never as counts.
4. Write a short report next to the ledger. In chat, give the operator
   a numbered decision list, any measure that rose since the last close
   first. Allowed proposals: close as duplicate, fold, cut, the smallest
   milestone move that fixes an inversion, merge directive text, or
   adopt; at most 10 reductions. The pass's results go into neither the
   release notes nor the board; the publish in {{step:Next milestone}} is separate.
5. Review `Later` from the same snapshot (`docs/ROADMAP.md`, Parking):
   list each `Later` item whose trigger has passed or whose reason no
   longer holds, as proposals for the operator to rule on.

A pass skipped here may run later against the copied snapshot, reported
as "late", with no rescan.
