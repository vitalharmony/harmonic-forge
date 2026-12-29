#!/usr/bin/env bash
# Install and enable the harmonic-forge#826 telemetry timers (and #1159's
# detector report, #1181's orphan reaper, #1188's LLM-usage harvest, and #1653's
# hourly temp reaper) as user units.
# Idempotent: re-running copies the current unit files and re-enables them.
set -euo pipefail
# Stand down the extractor (harmonic-forge#907; the operator authorizes it):
#   systemctl --user disable --now forge-thread-extract.timer
# A failed run (keyring locked, machine off for days) leaves the watermark in
# place, so the next successful run re-covers the whole gap; extraction dedupes.
here="$(cd "$(dirname "$0")" && pwd)"
dest="$HOME/.config/systemd/user"
mkdir -p "$dest"
for unit in forge-transcript-backup forge-ci-history forge-thread-extract forge-detector-report forge-llm-usage; do
  install -m 644 "$here/systemd/$unit.service" "$here/systemd/$unit.timer" "$dest/"
done
# harmonic-forge#1181: the orphan reaper's units live beside it in tools/lane/.
install -m 644 "$here/../lane/systemd/forge-orphan-reap.service" \
  "$here/../lane/systemd/forge-orphan-reap.timer" "$dest/"
# harmonic-forge#1653: the temp reaper's units live beside tmp_sweep.py in tools/lane/.
install -m 644 "$here/../lane/systemd/forge-tmp-reap.service" \
  "$here/../lane/systemd/forge-tmp-reap.timer" "$dest/"
# harmonic-forge#1305: the CLI updater's units live beside it in tools/lane/.
install -m 644 "$here/../lane/systemd/forge-cli-update.service" \
  "$here/../lane/systemd/forge-cli-update.timer" "$dest/"
# harmonic-forge#1786: the memory store's committer; its units live in tools/memory/.
install -m 644 "$here/../memory/systemd/forge-memory-commit.service" \
  "$here/../memory/systemd/forge-memory-commit.timer" "$dest/"
systemctl --user daemon-reload
systemctl --user enable --now forge-transcript-backup.timer forge-ci-history.timer forge-thread-extract.timer forge-detector-report.timer forge-orphan-reap.timer forge-llm-usage.timer forge-cli-update.timer forge-tmp-reap.timer forge-memory-commit.timer
systemctl --user list-timers --no-pager | grep -E "forge-(transcript-backup|ci-history|thread-extract|detector-report|orphan-reap|llm-usage|cli-update|tmp-reap|memory-commit)"
