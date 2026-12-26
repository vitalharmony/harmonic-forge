From here until {{step:Verify installed}} is done,
merge nothing else to forge `main`, or the live checkout ends up past the tag.
The log's command reads no boundary from `mise.toml`.
Print a **Consumer changes** section for the notes from the same log, with
`python3 skills/release/consumer_check.py notes --log <scratch path>`, run in
the background with its output to a file (it can outlast the default command
limit): it reads each `harmonic-forge#N` the log names, by number, and lists the
consumer issues (`hrse#3049`) that issue's body and comments reference.
It reads nothing else: check every closed issue by number for other
reference forms (`H3049`, an issue URL), and read each gap issue from {{step:Notes source}}
(in the milestone, not named by the log) the same way; add what you find
by hand.
Keep the section's "Unlinked entries" visible to the operator, and trim a
listed issue only on the operator's word.
