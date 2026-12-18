#!/usr/bin/env bash
# Build and deploy one bridge release on the target host (run as root
# on the bridge host). Replaces the manual rsync/pip/npm steps: builds the app
# wheel, creates the release venv from the verified wheelhouse, runs
# the test suite, installs fan-out deps, switches `current`, restarts
# the bridge unit, and prunes old releases automatically.
#
# Usage:
#   build-release.sh <doorbell|e1> <release-name> <source-dir> [--skip-tests] [--keep N] [--dry-run]
#
# <source-dir> is a checkout/copy of this repo at the desired revision
# (rsync it to the host first, e.g. to /root/<release>-src). The app
# wheel is built from it; dependency wheels are reused from
# <instance-root>/artifacts/wheels (built from
# deploy/native/requirements.lock.txt on first use).
#
# Environment:
#   BUILDER_VENV  venv with setuptools/wheel for the app build
#                 (default: /opt/reolink-doorbell-bridge/artifacts/reproduce-venv)
#   JOURNAL_SYSTEM_MAX_USE / JOURNAL_RUNTIME_MAX_USE /
#   JOURNAL_SYSTEM_KEEP_FREE / JOURNAL_MAX_RETENTION_SEC
#                 journald log-cap values provisioned on every deploy
#                 (defaults 100M / 50M / 500M / 14day)
set -euo pipefail

INSTANCE="${1:?usage: build-release.sh <doorbell|e1> <release> <source-dir> [flags]}"
RELEASE="${2:?missing release name}"
SRC="${3:?missing source dir}"
SKIP_TESTS=0
KEEP=2
DRY_RUN=0
shift 3 || true
while [ $# -gt 0 ]; do
    case "$1" in
        --skip-tests) SKIP_TESTS=1 ;;
        --keep) KEEP="${2:?--keep needs a number}"; shift ;;
        --dry-run) DRY_RUN=1 ;;
        *) echo "unknown flag: $1" >&2; exit 2 ;;
    esac
    shift
done

case "$INSTANCE" in
    doorbell) ROOT=/opt/reolink-doorbell-bridge ;;
    e1) ROOT=/opt/reolink-e1-bridge ;;
    *) echo "unknown instance: $INSTANCE (doorbell|e1)" >&2; exit 2 ;;
esac
UNIT="reolink-${INSTANCE}-bridge"
BUILDER_VENV="${BUILDER_VENV:-/opt/reolink-doorbell-bridge/artifacts/reproduce-venv}"
NODE_BIN="$ROOT/node/bin"
[ -x "$NODE_BIN/node" ] || NODE_BIN=/opt/reolink-doorbell-bridge/node/bin
DEST="$ROOT/releases/$RELEASE"
WHEELS="$ROOT/artifacts/wheels"

run() {
    echo "+ $*"
    if [ "$DRY_RUN" = "0" ]; then "$@"; fi
}

free_mb() { df -Pm / | awk 'NR==2 {print $4}'; }

# Provision the journald log cap: the bridge logs only to the journal,
# and an uncapped journal fills this small host disk. Idempotent —
# installs the drop-in and restarts journald only when it changed.
provision_journald_cap() {
    local sanitize='tr -cd A-Za-z0-9.'
    local sysmax runmax keepfree retention target tmp
    sysmax=$(printf '%s' "${JOURNAL_SYSTEM_MAX_USE:-100M}" | eval "$sanitize")
    runmax=$(printf '%s' "${JOURNAL_RUNTIME_MAX_USE:-50M}" | eval "$sanitize")
    keepfree=$(printf '%s' "${JOURNAL_SYSTEM_KEEP_FREE:-500M}" | eval "$sanitize")
    retention=$(printf '%s' "${JOURNAL_MAX_RETENTION_SEC:-14day}" | eval "$sanitize")
    target="/etc/systemd/journald.conf.d/camera-proxy.conf"
    tmp=$(mktemp)
    printf '[Journal]\nSystemMaxUse=%s\nSystemKeepFree=%s\nRuntimeMaxUse=%s\nMaxRetentionSec=%s\n' \
        "$sysmax" "$keepfree" "$runmax" "$retention" > "$tmp"
    if [ "$DRY_RUN" = "1" ]; then
        echo "+ install journald cap $target (SystemMaxUse=$sysmax RuntimeMaxUse=$runmax SystemKeepFree=$keepfree MaxRetentionSec=$retention)"
        rm -f "$tmp"
        return 0
    fi
    if cmp -s "$tmp" "$target"; then
        echo "journald cap already in place ($target)"
    else
        mkdir -p "$(dirname "$target")"
        cp "$tmp" "$target"
        echo "installed journald cap $target (SystemMaxUse=$sysmax RuntimeMaxUse=$runmax SystemKeepFree=$keepfree MaxRetentionSec=$retention); restarting journald"
        systemctl restart systemd-journald || echo "WARNING: journald restart failed; cap applies on next journald start" >&2
    fi
    rm -f "$tmp"
}

echo "== instance=$INSTANCE release=$RELEASE src=$SRC root=$ROOT keep=$KEEP dry_run=$DRY_RUN"
if [ "$(free_mb)" -lt 1500 ]; then
    echo "low disk ($(free_mb)MB free): pruning first"
    run "$(dirname "$0")/prune-releases.sh" "$ROOT" "$KEEP"
fi
[ "$(free_mb)" -ge 800 ] || { echo "ERROR: only $(free_mb)MB free on /; refusing" >&2; exit 1; }
provision_journald_cap

run mkdir -p "$DEST" "$WHEELS"
if [ "$DRY_RUN" = "0" ]; then
    cp -a "$SRC"/. "$DEST"/
    # Pin flvlib3 to the commit recorded in the lock (staged-release rule).
    sed -i 's|flvlib3@https://github.com/zkonge/flvlib3/archive/master.zip|flvlib3@https://github.com/zkonge/flvlib3/archive/5f7ba118afb25da3b2053fe8caa3e0e0eefe7c07.zip|' "$DEST/requirements.txt"
fi

if [ "$(ls "$WHEELS"/*.whl 2>/dev/null | wc -l)" -lt 10 ]; then
    echo "wheelhouse empty/small: building dependency wheels from lock"
    run "$BUILDER_VENV/bin/pip" wheel --no-deps --wheel-dir "$WHEELS" -r "$DEST/deploy/native/requirements.lock.txt"
fi

# The app wheel is rebuilt every deploy; drop stale builds from the
# shared wheelhouse first — after a version bump, two unifi-cam-proxy
# wheels side by side make the glob install below unresolvable.
run rm -f "$WHEELS"/unifi_cam_proxy-*.whl

run "$BUILDER_VENV/bin/pip" wheel --no-deps --no-build-isolation --wheel-dir "$WHEELS" "$DEST"

if [ "$DRY_RUN" = "0" ]; then
    rm -rf "$DEST/venv" "$DEST/build"
    python3 -m venv "$DEST/venv"
    "$DEST/venv/bin/pip" install --no-index --no-deps "$WHEELS"/*.whl
    "$DEST/venv/bin/pip" check
    (cd "$WHEELS" && sha256sum *.whl > SHA256SUMS)
    if [ "$SKIP_TESTS" = "0" ]; then
        (cd "$DEST" && venv/bin/python -m pytest -q)
    fi
    (cd "$DEST/deploy/ai-fanout" && PATH="$NODE_BIN:$PATH" npm ci --omit=dev --no-audit --no-fund)
    if [ "$SKIP_TESTS" = "0" ]; then
        (cd "$DEST" && PATH="$NODE_BIN:$PATH" node --test deploy/ai-fanout/*.test.mjs)
    fi
fi

run ln -sfn "$DEST" "$ROOT/current"
run systemctl restart "$UNIT.service"
sleep 5
if [ "$DRY_RUN" = "0" ]; then
    systemctl show "$UNIT" -p MainPID -p ActiveState --no-pager
    # Fan-out (when installed/enabled AND active for this instance)
    # runs from the same current symlink — restart it so it picks up
    # the new release instead of running stale code from a pruned
    # directory. A deliberately stopped fan-out is left stopped.
    if systemctl is-enabled "reolink-${INSTANCE}-fanout.service" >/dev/null 2>&1 \
        && systemctl is-active "reolink-${INSTANCE}-fanout.service" >/dev/null 2>&1; then
        run systemctl restart "reolink-${INSTANCE}-fanout.service"
        sleep 3
        systemctl show "reolink-${INSTANCE}-fanout" -p MainPID -p ActiveState --no-pager
    fi
fi

# Automatic cleanup: keep the newest $KEEP releases (current always kept).
run "$(dirname "$0")/prune-releases.sh" "$ROOT" "$KEEP"
echo "== done. disk:"; df -h / | tail -1
