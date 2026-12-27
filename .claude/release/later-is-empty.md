the milestone does not close while `Later` holds an open issue. During
{{step:Milestone empty}}, read the `Later` count with
`gh api repos/vitalharmony/harmonic-forge/milestones --jq '.[] | select(.title=="Later") | {number,open_issues}'`,
and tell the operator the count then, so that placing the issues does not wait for the tag.
Do the rest last before {{step:Next milestone}}, each time that step starts or
goes on after a stop, but only while the milestone it closes is still open.
1. Read the `Later` count again with the same command. If it prints
   nothing, stop and ask the operator.
2. While `open_issues` is not 0, do not start {{step:Next milestone}}. Give the
   operator the count and the page that lists the issues,
   `https://github.com/vitalharmony/harmonic-forge/milestone/<number>`, then
   stop and ask them to place, fold or close each one. Move only issues that
   the operator names by number, with the move command in
   {{step:Milestone empty}}. Then go back to item 1.
