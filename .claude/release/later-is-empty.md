the milestone does not close while `Later` holds an open issue. With the
other lines in {{step:Milestone empty}}, ask for `SCAN F open-issues: <reason>`,
read the `Later` count with
`gh api repos/vitalharmony/harmonic-forge/milestones --jq '.[] | select(.title=="Later") | {number,open_issues}'`,
and tell the operator the count then, so that placing the issues does not wait for the tag.
Do the rest last before {{step:Next milestone}}, again in a session that resumes at
that step, and again whenever that step stopped to ask before its close.
1. Read the `Later` count again with the same command. If it prints
   nothing, stop and ask the operator.
2. If `~/Harmonic_Projects/reports/release-reviews/forge-v{{version}}.0/` already
   holds this step's copy of the snapshot, use that copy and do not scan.
   Otherwise, under the operator's `SCAN F open-issues` line, run exactly one
   unprojected scan:
   `python3 tools/gh/bounded_scan.py --repo F --scope open-issues`.
   It prints the snapshot's path; the issues are in `pages[].items[]`. A later
   scan overwrites that snapshot in place, so copy it into that folder. If the
   scan fails, or the snapshot's `truncated` is true or it holds no items, copy
   nothing and tell the operator: with a count of 0, go on without a snapshot;
   with any other count, stop and ask.
3. While `open_issues` is not 0, do not start {{step:Next milestone}}: show
   the operator every item of the snapshot whose milestone is `Later`, then
   stop and ask them to place, fold or close each one. If those items do
   not account for the count, say so and ask for the missing issue
   numbers: the snapshot can be older than the issue. Move only issues
   that the operator names by number, with the move command in
   {{step:Milestone empty}}, and write each number and its new milestone in the
   record. Then read the count again. Never scan again.
