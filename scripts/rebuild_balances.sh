#!/usr/bin/env bash
# Rebuild AB (balance) keys from the UTXO set on a systemd install.
#
#   sudo scripts/rebuild_balances.sh            # dry run, reports the damage
#   sudo scripts/rebuild_balances.sh --write    # persist
#
# Needs no daemon: balances are summed from the local UTXO keyspace. Arguments
# are passed through (--show, --write-batch, --verbose). Override the unit name
# with SERVICE=... if it is not rxindexer.
set -euo pipefail
exec "$(dirname "${BASH_SOURCE[0]}")/_with_index_stopped.sh" \
    rebuild_balances.py "$@"
