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
   handoffs: the `{{next}}` items in the snapshot from {{step:Refinement pass}}, each read by
   number.

Once the release is current, Lane 1 writes the handoff of each of its issues in
that snapshot that has none, epics left out, and gives a task-list entry to each
of those and to each open `tooling-exception` issue that already has a handoff.
