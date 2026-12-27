two proposals. The operator rules on both, and
nothing is moved or filed without that.
1. Committed core: read the closed release's committed-core issue numbers
   from its `docs/ROADMAP.md` section, and ask the operator only if they are
   missing there. Count those with `state_reason`
   `completed` in the snapshot from {{step:Notes source}}, and read by number any that it lacks. Propose a core of that size, never
   above 11, for each remaining planned release. Once the operator approves
   a release's core, record its size and issue numbers in that release's
   ROADMAP section, in the next PR.
2. What this close or tag releases. Recorded deferrals: the forge files
   in `~/.claude/state/belt/candidates/deferrals/` name the issue and not
   the trigger, so read each issue's deferral comment by number. Parked
   handoffs: the `{{next}}` items in the snapshot from {{step:Later is empty}}, and every
   issue that the record says moved to `{{next}}` in that step, each read by number.
   If that step got no snapshot, say so and ask the operator for the numbers.
