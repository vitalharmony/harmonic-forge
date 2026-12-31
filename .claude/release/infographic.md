Update the public page, `infographic/machine.html`, in the release worktree. The
merge to `main` publishes it.

Save the published page in a scratch folder, with
`git show origin/main:infographic/machine.html`. That is the page before, also
when the release was started again and an edit is already committed.

Run each figure's command from the release worktree. `<hrse>` is what
`git -C ~/Harmonic_Projects/HRSE2 rev-parse origin/main` prints after
`git -C ~/Harmonic_Projects/HRSE2 fetch origin`, and `<forge>` is the release
worktree's `HEAD`.

Merged pull requests:
```
git -C ~/Harmonic_Projects/HRSE2 log --first-parent --since=2026-07-01 --format=%s <hrse> | grep -c -E '\(#[0-9]+\)$|^Merge pull request'
```
The app's version (`v3.2.0-109-…` is written `v3.2.109`):
```
git -C ~/Harmonic_Projects/HRSE2 describe --tags <hrse>
```
Lines of backend, to the nearest thousand:
```
git -C ~/Harmonic_Projects/HRSE2 archive <hrse> backend/app | tar -xO --wildcards '*.py' | wc -l
```
Lines of frontend, to the nearest thousand:
```
git -C ~/Harmonic_Projects/HRSE2 archive <hrse> frontend/src | tar -xO --wildcards '*.ts' '*.tsx' | wc -l
```
Backend tests:
```
git -C ~/Harmonic_Projects/HRSE2 grep -h -E '^\s*(async )?def test_' <hrse> -- backend tests | wc -l
```
Forge's own rules:
```
git grep -c '^id = ' <forge> -- tools/rules/registry.toml
```
All ID-tracked rules:
```
{ git grep -h -o -E '<!-[-] R-[0-9]+ -->' <forge> -- rules 3-lane-protocol.md skills templates; git -C ~/Harmonic_Projects/HRSE2 grep -h -o -E '<!-[-] R-[0-9]+ -->' <hrse> -- .claude/rules .claude/skills CLAUDE.md docs; } | sort -u | wc -l
```
Repos:
```
git show <forge>:rules/lane-shorthand.md | grep -c -E '^\| `[A-Z]` \|'
```
Hook scripts, written as "60+", so change it only when the count leaves the sixties:
```
git show <forge>:docs/reference/hooks.md | grep -o -E '^\| \[`[a-z0-9_]+\.py`' | sort -u | wc -l
```
The page's "3 accounts" is the number of different owners in the repo table that
the Repos command reads. Re-check it only when that table changed.

Update the figures, the "Last updated" date and the forge version in
`infographic/machine.html`. The version is the release being cut.

Read the log from {{step:Notes source}} for changes to the rules and tools that the
page's statements describe. Re-check only those statements, and edit about three of
them at most, for shipped work only.

Render the page before and after, where `<before>` is the saved page:
```
PLAYWRIGHT_BROWSERS_PATH=~/Harmonic_Projects/HRSE2/frontend/.playwright-browsers node .claude/release/render_infographic.js ~/Harmonic_Projects/HRSE2/frontend/node_modules/playwright <before> infographic/machine.html <scratch folder>
```
It must exit 0. Exit 1 lists text that is newly clipped, off the canvas or
overlapping, and exit 2 means that it could not check.

Show the operator `before.png` and `after.png` from the scratch folder with the draft
notes. This is part of that stop and adds no other.

If the page is not ready, for any reason, put the published page back with
`git restore --source=origin/main infographic/machine.html` and go on. It keeps its
older date, the notes say so in one line, and it never blocks the tag.
