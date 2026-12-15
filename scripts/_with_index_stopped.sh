#!/usr/bin/env bash
# Run a maintenance script against the live index on a systemd install.
#
#   scripts/_with_index_stopped.sh <python-script> [args...]
#
# Resolves the venv, the service user and the service's own environment from the
# unit file, so DB_DIRECTORY/DAEMON_URL/COIN/NET never have to be retyped (and
# cannot drift from what the server actually uses). Stops the indexer for the
# duration -- RocksDB/LevelDB allow a single writer -- and always restarts it,
# including on failure or Ctrl-C.
#
# Not called directly: see rebuild_balances.sh and repair_display_addresses.sh.
#
#   SERVICE=...        override the unit name (default rxindexer)
#   REQUIRE_VARS=...   space-separated env vars the script needs present
set -euo pipefail

SERVICE="${SERVICE:-rxindexer}"
REQUIRE_VARS="${REQUIRE_VARS:-DB_DIRECTORY}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

die() { echo "error: $*" >&2; exit 1; }

[[ $# -ge 1 ]] || die "usage: $(basename "$0") <python-script> [args...]"
TARGET="$1"; shift
SCRIPT="$ROOT/scripts/$(basename "$TARGET")"

[[ -f "$SCRIPT" ]] || die "cannot find $SCRIPT"
command -v systemctl >/dev/null || die "systemctl not found -- not a systemd host"
systemctl cat "$SERVICE" >/dev/null 2>&1 \
    || die "no such unit: $SERVICE (override with SERVICE=<name>)"

# --- python: prefer the unit's own interpreter, else the venv, else python3 ---
EXEC_START="$(systemctl show "$SERVICE" -p ExecStart --value || true)"
PYTHON="$(sed -n 's/.*path=\([^ ;]*python[0-9.]*\).*/\1/p' <<<"$EXEC_START" | head -1)"
[[ -n "${PYTHON:-}" && -x "$PYTHON" ]] || PYTHON="$ROOT/venv/bin/python"
[[ -x "$PYTHON" ]] || PYTHON="$(command -v python3 || true)"
[[ -n "${PYTHON:-}" && -x "$PYTHON" ]] || die "no usable python interpreter found"

# --- user: run as whoever owns the DB, not blindly as root ---
RUN_AS="$(systemctl show "$SERVICE" -p User --value || true)"
[[ -n "$RUN_AS" ]] || RUN_AS="root"

# --- environment: EnvironmentFile= first, then inline Environment= ---
# Gathered one KEY=VALUE per line, then passed to env(1) as an array so values
# containing spaces survive intact.
ENV_TMP="$(mktemp)"
cleanup_tmp() { rm -f "$ENV_TMP"; }
trap cleanup_tmp EXIT

# systemd prints files as "/path (ignore_errors=no)"; strip the annotations
# before splitting, or the parenthesised half is read back as a filename.
while read -r ef; do
    [[ -n "$ef" ]] || continue
    ef="${ef#-}"                      # systemd's optional-file marker
    [[ -r "$ef" ]] || { echo "warning: EnvironmentFile $ef unreadable" >&2; continue; }
    grep -vE '^[[:space:]]*(#|$)' "$ef" >>"$ENV_TMP" || true
done < <(systemctl show "$SERVICE" -p EnvironmentFiles --value 2>/dev/null \
         | sed 's/ *([^)]*)//g' | tr ' ' '\n')

# Inline Environment= entries are space-separated KEY=VALUE pairs.
systemctl show "$SERVICE" -p Environment --value 2>/dev/null \
    | tr ' ' '\n' | grep -E '^[A-Za-z_][A-Za-z0-9_]*=' >>"$ENV_TMP" || true

for var in $REQUIRE_VARS; do
    grep -qE "^[[:space:]]*${var}=" "$ENV_TMP" \
        || die "$var not in the unit's environment -- check 'systemctl cat $SERVICE'"
done

# Strip any surrounding quotes for the display line only; env(1) gets the raw value.
DB_DIR="$(grep -E '^[[:space:]]*DB_DIRECTORY=' "$ENV_TMP" | tail -1 \
          | cut -d= -f2- | sed -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/")"

mapfile -t ENV_ARGS <"$ENV_TMP"

echo "service : $SERVICE (user: $RUN_AS)"
echo "script  : $(basename "$SCRIPT")"
echo "python  : $PYTHON"
echo "database: $DB_DIR"
echo "mode    : $([[ " $* " == *" --write "* ]] && echo 'WRITE' || echo 'dry run')"
echo

WAS_ACTIVE=0
if systemctl is-active --quiet "$SERVICE"; then
    WAS_ACTIVE=1
    echo "stopping $SERVICE (exclusive database lock)..."
    systemctl stop "$SERVICE"
fi

finish() {
    local rc=$?
    if [[ "$WAS_ACTIVE" == "1" ]]; then
        echo
        echo "starting $SERVICE..."
        systemctl start "$SERVICE" || echo "WARNING: failed to start $SERVICE" >&2
    fi
    cleanup_tmp
    exit "$rc"
}
trap finish EXIT INT TERM

STATUS=0
if [[ "$RUN_AS" == "root" || "$RUN_AS" == "$(id -un)" ]]; then
    env "${ENV_ARGS[@]}" "$PYTHON" "$SCRIPT" "$@" || STATUS=$?
else
    # runuser keeps the environment we built; `su -c` would reset it.
    runuser -u "$RUN_AS" -- env "${ENV_ARGS[@]}" "$PYTHON" "$SCRIPT" "$@" || STATUS=$?
fi

exit "$STATUS"
