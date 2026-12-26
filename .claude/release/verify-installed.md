in the live checkout,
`git fetch origin --tags`, then `git merge --ff-only origin/main`. Then
`git ls-remote --exit-code --tags origin v{{version}}.0` must exit 0 (exit 2
means the tag never reached GitHub: go back to the push in {{step:Tag}}; on any other
exit, stop and ask the operator),
`git describe --tags --exact-match` must print `v{{version}}.0`,
`git status --short` must be empty, and
`python3 tools/lane/check_installed_lane_sources.py --expected-root tools/lane`
must exit 0. Without that flag the check only shows that the launchers
agree with each other. Post all four outputs on `<r>` with
`mise run lane-comment`, first with `--dry-run`, then the same line without
it. If something merged first, never move the tag: report it and let the
operator rule on what counts as installed.
Start {{step:Next milestone}} only once this comment is posted and read back.
