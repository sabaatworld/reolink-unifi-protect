#!/usr/bin/env bash
# Prune old bridge releases, keeping the newest N (and always the
# release `current` points at). Run by reolink-prune.timer weekly and
# by build-release.sh before/after installs.
#
# Usage: prune-releases.sh <instance-root> [keep=2] [--dry-run]
#   e.g. prune-releases.sh /opt/reolink-e1-bridge 2
set -euo pipefail

ROOT="${1:?usage: prune-releases.sh <instance-root> [keep] [--dry-run]}"
KEEP="${2:-2}"
DRY_RUN=0
for arg in "$@"; do
    [ "$arg" = "--dry-run" ] && DRY_RUN=1
done

RELEASES_DIR="$ROOT/releases"
[ -d "$RELEASES_DIR" ] || exit 0

CURRENT_TARGET=""
if [ -L "$ROOT/current" ]; then
    CURRENT_TARGET="$(readlink -f "$ROOT/current")"
fi

# Newest first by mtime.
mapfile -t DIRS < <(find "$RELEASES_DIR" -mindepth 1 -maxdepth 1 -type d -printf '%T@ %p\n' | sort -rn | cut -d' ' -f2-)

kept=0
for dir in "${DIRS[@]}"; do
    keep_it=0
    if [ "$kept" -lt "$KEEP" ]; then
        keep_it=1
    fi
    if [ -n "$CURRENT_TARGET" ] && [ "$dir" = "$CURRENT_TARGET" ]; then
        keep_it=1
    fi
    if [ "$keep_it" = "1" ]; then
        kept=$((kept + 1))
        continue
    fi
    size="$(du -sh "$dir" 2>/dev/null | cut -f1)"
    if [ "$DRY_RUN" = "1" ]; then
        echo "would remove $dir ($size)"
    else
        echo "removing $dir ($size)"
        rm -rf "$dir"
    fi
done

echo "kept $kept release(s) in $RELEASES_DIR"
df -h / | tail -1
