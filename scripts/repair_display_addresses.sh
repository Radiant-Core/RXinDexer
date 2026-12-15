#!/usr/bin/env bash
# Repair AD (display address) keys against the live index on a systemd install.
#
#   sudo scripts/repair_display_addresses.sh            # dry run, writes nothing
#   sudo scripts/repair_display_addresses.sh --write    # persist
#
# Needs a reachable daemon: scriptPubKeys live only in the node, not the index.
# Arguments are passed through (--top, --all, --verbose). Override the unit name
# with SERVICE=... if it is not rxindexer.
set -euo pipefail
REQUIRE_VARS="${REQUIRE_VARS:-DB_DIRECTORY DAEMON_URL}" \
exec "$(dirname "${BASH_SOURCE[0]}")/_with_index_stopped.sh" \
    repair_display_addresses.py "$@"
