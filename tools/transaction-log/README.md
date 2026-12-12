# transaction-log view, rendered from git at read time

A short, recent-history context primer for agents. It is not a changelog
and not a replacement for `git log`. **There is no `transaction-log.md`.**
The view is derived from git each time it is read (harmonic-forge#883).

## Why this exists

A session-bound agent starting fresh has no memory of what other sessions
committed recently unless it re-derives it from `git log`, which is easy
to skip. The view hands it that summary at session start without a query.

## How it is delivered

- **Session start (optional, per repo):** `tools/hooks/transaction_log_context.py`
  is a SessionStart hook. It emits the view as
  `hookSpecificOutput.additionalContext`, capped at 40 entries / 6000
  characters by default, and exits 0 with no output on any failure, so it
  never blocks a session.
- **On demand:** a project's `mise run transaction-log [--all] [--out <path>]`
  task calls `transaction_log.py`. `--all` drops the caps; `--out` writes a
  file (for example, a scratch file for release-notes synthesis).

A repo adds the task to its own `mise.toml`, with its own boundary. The hook
is optional: harmonic-forge does not register it (harmonic-forge#1777), and a
consuming repo registers it in its own `.claude/settings.json` only if it wants
the log injected at SessionStart.

## The renderer

`transaction_log.py` exposes `render(repo, boundary, max_entries=None,
max_chars=None) -> str` and a CLI. It makes one
`git log --first-parent --shortstat` pass. Each entry is `## <subject>`
plus the commit's shortstat line. Bodies and trailers (`Co-Authored-By`,
`Claude-Session`) are dropped. Entries are newest first. When a cap
truncates, a final line names how many older entries were omitted.

Boundaries:

| Boundary | Starts at | Used by |
|---|---|---|
| `recent:<N>` | the last N first-parent commits on HEAD | harmonic-forge (no version to bump) |
| `version-minor:<relpath>` | the newest `vX.Y.0` tag reachable from HEAD (the nearest exact `vX.Y.0` tag to HEAD, as `git describe --tags --match 'v[0-9]*.[0-9]*.0' --abbrev=0 HEAD` would pick it minus pre-release matches), range `<tag>..HEAD` | HRSE2 (`frontend/package.json`) |

`version-minor` details, each one found by review rather than chosen for
taste:
- The tag marks the release, not a version file's history. The renderer
  used to take the oldest `git log -S'"version": "X.Y.0"'` hit, which in
  HRSE2 was a brief 3.0.0 in July, months before the real 3.0.0 release: the
  3.1 view rendered 1,453 entries where the release held 118
  (harmonic-forge#1372).
- `<relpath>` is still required and still accepted, so no caller edits, but
  it is no longer read.
- Patch bumps never move the boundary: only an exact `vX.Y.0` tag does.
  Pre-release and suffixed tags (`v3.2.0-rc.0`, `v3x.2y.0`,
  `v3.2.0+build.0`) are skipped when choosing, so a nearer one never hides
  the release tag behind it; with no exact tag at all, it raises.
- Between `bump b` and the new tag, the boundary is still the previous
  minor's tag, so the view then spans the whole release. Once the tag exists
  the window is empty.
- No reachable `vX.Y.0` tag, or an unresolvable boundary, raises. It never
  falls back to the full history.

The summary stays deterministic, with no LLM call. That was evaluated and
rejected earlier: a local 2B model failed about 25% of the time, and each
failure fell back to the diffstat anyway.

## Why the committed file was dropped

Every committed variant of this view failed in a new way, because a
summary of git history committed back into git is stale as soon as the next
commit lands, and two branches that write it collide:

| Occurrence | Symptom |
|---|---|
| hrse#242 | an append written after the commit left the tree permanently dirty |
| harmonic-forge#376 | every pair of concurrent branches conflicted at the fixed anchor line, papered over with a `.gitattributes` union merge driver |
| hrse#1511 | the append missed every PR-squash merge (zero entries for a whole release's final push) |
| hrse#1529, hrse#1853 | a regenerated, committed view needed its own regen-only commits |
| hrse#1764 | sessions trusted a stale committed copy, which needed a staleness detector |

Rendering at read time removes the whole class: nothing is tracked, so
there is nothing to conflict, clear, regenerate or detect as stale.
`transaction-log.md` is in `.gitignore` so a stray local copy is never
committed again.

## Migrating a branch cut before the untrack

A branch that still writes `transaction-log.md` (one committed through the
old `mise run commit`, before harmonic-forge#883 or hrse#2186 merged) hits a
`CONFLICT (modify/delete)` on that file when it is rebased onto or merged
with `main`. The old `.gitattributes` union merge driver never covered a
deletion. The resolution is always to keep the deletion:

```
git rm transaction-log.md && git rebase --continue    # or: git commit, for a merge
```

Nothing is lost; the view is rendered from the same history.
