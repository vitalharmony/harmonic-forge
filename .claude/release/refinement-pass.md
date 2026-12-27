the tag and the milestone close are already done, so nothing here can
hold the release. One pass measures the corpus and proposes reductions
and justified adoptions, so the measures trend to zero. Until the
follow-on skill ships it is this by-hand checklist. It runs no scan: it
reads the snapshot that {{step:Later is empty}} copied, and reads by number
any issue that has moved since. If that step got no snapshot, stop this pass and
ask the operator.
1. Write `ledger.json` next to that snapshot, in
   `~/Harmonic_Projects/reports/release-reviews/forge-v{{version}}.0/`, in
   harmonic-forge#1788's shape: `{repo, sha, tag, boundary_kind, review date}`,
   then one row per measure.
2. Compute the eight measures, each net of the operator's keep rulings:
   duplicate issues; milestone inversions, from native `blocked_by`
   edges; held issues in the **next** release (the closing one is
   empty); issues in the next release with no posted handoff; `Later`
   items older than 3 releases (on forge's first close, report age in
   days, since no earlier tag exists); near-duplicate directive
   sections; restated rules,
   `python3 tools/rules/query_rules.py --duplicates`; and memory
   DUP/FOLD counts, `python3 tools/memory/memory_triage.py --counts`.
   List contradictions and stale text as proposals, never as counts.
3. Write a short report next to the ledger. In chat, give the operator
   a numbered decision list, any measure that rose since the last close
   first. Allowed proposals: close as duplicate, fold, cut, the smallest
   milestone move that fixes an inversion, merge directive text, or
   adopt; at most 10 reductions. The pass's results go into neither the
   release notes nor the board; the publish in {{step:Next milestone}} is separate.

A pass skipped here may run later against the copied snapshot, reported
as "late", with no rescan.
