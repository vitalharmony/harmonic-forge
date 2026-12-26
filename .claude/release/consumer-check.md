every onboarded repo in
`projects.toml` reads forge live, so confirm each still verifies against this release:
`python3 skills/release/consumer_check.py table`. It runs
`sync_rules.py --verify --project <path>` and, where `.claude/effects.toml`
exists, `tools/registry/effects.py validate --repo-root <path>` per repo,
plus `tools/lane/check_installed_lane_sources.py` once, and prints one
repo × check table of pass / fail / unreachable / n.a. A missing or
unreadable checkout reads `unreachable`, never pass. Show every `fail` or
`unreachable` row to the operator as a numbered finding, then stop and ask for
a ruling on each. If it exits 2 or prints no table, it checked nothing: stop and
ask the operator. The check edits no consumer repo and
makes no network call, so a cross-account repo is read through its local
checkout only. It runs only from the manifest's forge checkout (the one
{{step:Clean and current}} cleaned) and exits 2 from any other checkout or worktree.
