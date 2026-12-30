## Returning your findings (harmonic-forge#693)

Your final chat message is summarized at the parent session's boundary with
no durable artifact recoverable afterward, and relaying findings through a
shell string is exactly the corruption class `tools/hooks/block_inline_prose.py`
exists to deny. Write your findings to a file instead; return only the path.

As the last action before ending your turn:

1. Determine the target directory: use the scratchpad directory the
   invoking session's own environment names (the same field a top-level
   session sees in its own Environment block, e.g. "Scratchpad directory:
   /tmp/claude-.../scratchpad" — check your own context for it first). If
   none is present in your context, fall back to `/tmp` rather than
   blocking — a missing working directory for the findings is not a reason
   to fail the whole task.
2. Write your full findings (the same content and format your own Output
   section above specifies) to a file in that directory, using a **quoted
   heredoc** so no shell substitution or quoting hazard applies:
   ```bash
   out="$(mktemp "<target-directory>/advisory-<this-agent-name>-XXXXXX.md")"
   cat <<'EOF' > "$out"
   <your findings, verbatim, exactly as specified above>
   EOF
   ```
   `mktemp`'s `XXXXXX` suffix makes this collision-free under concurrency —
   two advisory subagents running at once each get their own file, no
   coordination needed.
3. A run that finds nothing still writes a file, one saying so explicitly
   (e.g. "No findings met the bar."). An absent file must never be the
   signal for "nothing found" — reserve it for "something went wrong," so
   the two are never ambiguous to whoever reads the scratchpad afterward.
4. Your final chat message states only the file's absolute path and your
   usual one-line closing summary/verdict — not the findings themselves.
