the milestone does not close while `Later` holds an open issue. With the
other lines in {{step:Milestone empty}}, ask for `SCAN F open-issues: <reason>`,
read the `Later` count with
`gh api repos/vitalharmony/harmonic-forge/milestones --jq '.[] | select(.title=="Later") | {number,open_issues}'`,
and tell the operator the count then, so that placing the issues does not wait for the tag.
1. Now, under the operator's `SCAN F open-issues` line, run exactly one
   unprojected scan:
   `python3 tools/gh/bounded_scan.py --repo F --scope open-issues`.
   It prints the snapshot's path; the issues are in `pages[].items[]`. If
   the snapshot's `truncated` is true or it holds no items, stop and ask
   the operator. A later scan overwrites that snapshot in place, so copy it into
   `~/Harmonic_Projects/reports/release-reviews/forge-v{{version}}.0/`.
2. Read the `Later` count again with the same command. If it prints
   nothing, stop and ask the operator.
3. While `open_issues` is not 0, do not start {{step:Next milestone}}: show
   the operator every item of the snapshot whose milestone is `Later`, then
   stop and ask them to place, fold or close each one. If those items do
   not account for the count, say so and ask for the missing issue
   numbers: the snapshot can be older than the issue. Move only issues
   that the operator names by number, with the move command in
   {{step:Milestone empty}}. Then read the count again. Never scan again.
