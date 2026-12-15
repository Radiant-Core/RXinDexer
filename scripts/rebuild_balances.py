#!/usr/bin/env python3
"""Rebuild AB (balance) keys in the analytics index from the UTXO set.

WHY THIS EXISTS
---------------
``AB`` keys are a derived cache: the balance of an address is by definition the
sum of its unspent outputs, and the UTXO keyspace (``b'u' + hashX + ...``) holds
exactly that, with the amount in each row's 8-byte value.  So ``AB`` can always
be recomputed locally and authoritatively -- no daemon, no RPC.

It needed recomputing because ``_get_balance`` used to ignore
``balance_deletes``.  When a balance hit zero ``_put_balance`` popped the key out
of ``balance_cache`` and recorded it in ``balance_deletes``; the next
``_get_balance`` in the same flush window then missed the cache, fell through to
``utxo_db``, and read the *pre-zeroing* value.  ``_put_balance`` wrote that stale
figure back and called ``balance_deletes.discard(key)``, cancelling the pending
delete -- so the key could never return to zero, and every later spend was
``max(0, inflated - small)``.  ``process_block`` handles all spends before all
adds, so an address drained and refunded inside one block hit this every time.
Measured against the real UTXO set, the top 200 addresses carried 3.71 billion
RXD of phantom balance, including fully-drained addresses still showing tens of
millions.

``_get_balance`` now returns 0 for a key pending deletion, so no new corruption
accumulates.  This script repairs what is already stored.

It also recomputes ``balance_distribution`` and ``balance_distribution_amounts``,
which are summaries over the same keyspace and were wrong for the same reason.
``age_distribution`` is NOT touched: it needs per-UTXO birth heights rather than
balances, and is a separate concern.

USAGE
-----
Needs the server's environment (DB_DIRECTORY, COIN, NET, DB_ENGINE) and the same
user, and the indexer must be stopped -- RocksDB/LevelDB allow a single writer.
No DAEMON_URL is required.

    sudo scripts/rebuild_balances.sh            # dry run, reports the damage
    sudo scripts/rebuild_balances.sh --write    # persist

Options::

    --write          persist changes (default is a dry run that writes nothing)
    --show N         list the N largest corrections (default 20)
    --write-batch N  keys per write batch (default 5000)
    --verbose        debug logging

NOTE ON REORGS
--------------
This writes AB keys directly, without recording undo entries -- matching what
_backfill_impl does.  Undo records written *before* the rebuild still reference
the old corrupt values, so a reorg reaching back past the rebuild could restore
some of them.  That window is bounded by reorg_limit and the corrected code then
converges again, but prefer to run this when the chain is not mid-reorg.
"""

import argparse
import asyncio
import logging
import os
import struct
import sys
import time
from collections import defaultdict
from typing import Dict, List, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from electrumx.lib.hash import HASHX_LEN  # noqa: E402
from electrumx.server.analytics_index import (  # noqa: E402
    BALANCE_BUCKETS, AnalyticsDBKeys,
)
from electrumx.server.db import DB  # noqa: E402
from electrumx.server.env import Env  # noqa: E402

DEFAULT_WRITE_BATCH = 5000

logger = logging.getLogger('rebuild-ab')


def collect_utxo_balances(db) -> Tuple[Dict[bytes, int], int]:
    """Sum the UTXO keyspace per hashX. This is the authoritative balance.

    Key layout matches _backfill_impl: b'u' + hashX + tx_hash_prefix +
    tx_pos(4) + tx_num(5); the value is a single little-endian uint64 amount.
    """
    balances: Dict[bytes, int] = defaultdict(int)
    rows = 0
    for db_key, db_value in db.utxo_db.iterator(prefix=b'u'):
        try:
            amount = struct.unpack('<Q', db_value)[0]
        except struct.error:
            logger.debug('bad utxo value at %s', db_key.hex())
            continue
        balances[db_key[1:1 + HASHX_LEN]] += amount
        rows += 1
        if rows % 1_000_000 == 0:
            logger.info('  scanned %d UTXO rows (%d addresses so far)',
                        rows, len(balances))
    return balances, rows


def bucket_name(amount: int, value_per_coin: int) -> str:
    coins = amount / value_per_coin
    for threshold, label in reversed(BALANCE_BUCKETS):
        if coins >= threshold:
            return label
    return BALANCE_BUCKETS[0][1]


def compute_distribution(truth: Dict[bytes, int], value_per_coin: int):
    counts = {label: 0 for _, label in BALANCE_BUCKETS}
    amounts = {label: 0 for _, label in BALANCE_BUCKETS}
    for amount in truth.values():
        if amount <= 0:
            continue
        b = bucket_name(amount, value_per_coin)
        counts[b] += 1
        amounts[b] += amount
    return counts, amounts


def diff_against_stored(db, truth: Dict[bytes, int]):
    """Compare every stored AB key against the truth.

    Consumes `truth` as it goes (popping matched keys), so whatever remains
    afterwards is an address holding UTXOs with no AB key at all.
    Returns (corrections, deletions, exact_count, stored_count).
    """
    corrections: List[Tuple[bytes, int, int]] = []   # (hashX, stored, correct)
    deletions: List[Tuple[bytes, int]] = []          # (hashX, stored)
    exact = stored_count = 0

    prefix = AnalyticsDBKeys.BALANCE
    for key, raw in db.utxo_db.iterator(prefix=prefix):
        stored_count += 1
        hashX = key[len(prefix):]
        try:
            stored = struct.unpack('<Q', raw)[0]
        except struct.error:
            stored = -1
        correct = truth.pop(hashX, 0)
        if correct <= 0:
            # Address holds no UTXOs: the key should not exist at all.
            deletions.append((hashX, stored))
        elif stored == correct:
            exact += 1
        else:
            corrections.append((hashX, stored, correct))

    return corrections, deletions, exact, stored_count


def apply_changes(db, corrections, deletions, missing, counts, amounts,
                  write_batch: int) -> int:
    """Persist corrected balances, drop dead keys, and refresh summaries."""
    import json

    changed = 0
    puts: List[Tuple[bytes, int]] = (
        [(hx, correct) for hx, _stored, correct in corrections]
        + [(hx, amount) for hx, amount in missing]
    )

    for start in range(0, len(puts), write_batch):
        with db.utxo_db.write_batch() as batch:
            for hashX, amount in puts[start:start + write_batch]:
                batch.put(AnalyticsDBKeys.BALANCE + hashX,
                          struct.pack('<Q', amount))
                changed += 1
        logger.info('  wrote %d/%d balance keys', changed, len(puts))

    for start in range(0, len(deletions), write_batch):
        with db.utxo_db.write_batch() as batch:
            for hashX, _stored in deletions[start:start + write_batch]:
                batch.delete(AnalyticsDBKeys.BALANCE + hashX)
                changed += 1
        logger.info('  deleted %d dead balance keys so far', changed - len(puts))

    with db.utxo_db.write_batch() as batch:
        batch.put(AnalyticsDBKeys.SUMMARY + b'balance_distribution',
                  json.dumps(counts).encode())
        batch.put(AnalyticsDBKeys.SUMMARY + b'balance_distribution_amounts',
                  json.dumps(amounts).encode())
    logger.info('  refreshed balance_distribution summaries')

    return changed


def close_db(db) -> None:
    """Release DB handles; DB exposes no close() of its own."""
    try:
        if getattr(db, 'utxo_db', None):
            db.utxo_db.close()
            db.utxo_db = None
    except Exception as exc:
        logger.debug('closing utxo_db: %s', exc)
    try:
        if getattr(db, 'history', None):
            db.history.close_db()
    except Exception as exc:
        logger.debug('closing history: %s', exc)


async def run(args) -> int:
    env = Env()
    db = DB(env)
    await db.open_for_serving()
    started = time.monotonic()
    vpc = env.coin.VALUE_PER_COIN

    try:
        # A wrong DB_DIRECTORY is not a loud failure: _open_dbs() treats an
        # empty path as a new database and creates it, and we would then
        # cheerfully "rebuild" nothing.
        if db.db_height <= 0:
            logger.error('database at %s reports height %d -- empty or newly '
                         'created.', env.db_dir, db.db_height)
            logger.error('check DB_DIRECTORY points at the live index.')
            return 2
        logger.info('opened index at %s (height %d)', env.db_dir, db.db_height)

        logger.info('summing the UTXO keyspace (this is the authoritative '
                    'balance)...')
        truth, utxo_rows = collect_utxo_balances(db)
        logger.info('scanned %d UTXO rows across %d addresses',
                    utxo_rows, len(truth))
        if utxo_rows == 0:
            logger.error('no UTXO rows found -- refusing to rewrite AB keys '
                         'from an empty scan.')
            return 3

        total_truth = sum(truth.values())

        # Computed before diff_against_stored consumes `truth`.
        counts, amounts = compute_distribution(truth, vpc)

        logger.info('comparing against stored AB keys...')
        corrections, deletions, exact, stored_count = diff_against_stored(
            db, truth)
        missing = sorted(truth.items(), key=lambda kv: -kv[1])

        over = [c for c in corrections if c[1] > c[2]]
        under = [c for c in corrections if 0 <= c[1] < c[2]]
        total_stored = (sum(c[1] for c in corrections if c[1] > 0)
                        + sum(d[1] for d in deletions if d[1] > 0)
                        + sum(c[2] for c in corrections if c[1] <= 0))

        logger.info('')
        logger.info('stored AB keys        : %d', stored_count)
        logger.info('  exactly correct     : %d', exact)
        logger.info('  overstated          : %d', len(over))
        logger.info('  understated         : %d', len(under))
        logger.info('  dead (no UTXOs left): %d', len(deletions))
        logger.info('missing AB keys       : %d', len(missing))
        logger.info('')
        logger.info('phantom balance to remove : %18.2f RXD',
                    max(0, sum(c[1] - c[2] for c in over)
                        + sum(d[1] for d in deletions if d[1] > 0)) / vpc)
        logger.info('balance to restore        : %18.2f RXD',
                    (sum(c[2] - c[1] for c in under)
                     + sum(a for _h, a in missing)) / vpc)
        logger.info('correct circulating total : %18.2f RXD',
                    total_truth / vpc)

        worst = sorted(corrections, key=lambda c: -abs(c[1] - c[2]))
        shown = worst[:args.show] + [
            (hx, 0, amount) for hx, amount in missing[:max(0, args.show // 4)]
        ]
        if shown:
            logger.info('')
            logger.info('largest corrections (hashX, stored -> correct):')
            for hashX, stored, correct in shown:
                logger.info('  %s  %16.2f -> %16.2f  (%+.2f)',
                            hashX.hex(), stored / vpc, correct / vpc,
                            (correct - stored) / vpc)
        if deletions:
            logger.info('')
            logger.info('largest dead keys to delete (balance is really zero):')
            for hashX, stored in sorted(deletions, key=lambda d: -d[1])[:args.show]:
                logger.info('  %s  %16.2f -> deleted', hashX.hex(), stored / vpc)

        pending = len(corrections) + len(deletions) + len(missing)
        if not pending:
            logger.info('')
            logger.info('every AB key already matches the UTXO set; nothing '
                        'to do.')
            return 0

        if not args.write:
            logger.info('')
            logger.info('DRY RUN -- nothing written. Re-run with --write to '
                        'correct %d keys.', pending)
            return 0

        logger.info('')
        logger.info('applying %d changes...', pending)
        changed = apply_changes(db, corrections, deletions, missing,
                                counts, amounts, args.write_batch)
        logger.info('rebuilt %d balance keys in %.1fs',
                    changed, time.monotonic() - started)
        logger.info('rich list reflects this within ANALYTICS_TOP_SCAN_TTL '
                    '(default 120s) of the next request.')
        return 0
    finally:
        close_db(db)


def main() -> int:
    parser = argparse.ArgumentParser(
        description='Rebuild AB (balance) keys from the UTXO set.')
    parser.add_argument('--write', action='store_true',
                        help='persist changes (default is a dry run)')
    parser.add_argument('--show', type=int, default=20,
                        help='list the N largest corrections (default 20)')
    parser.add_argument('--write-batch', type=int, default=DEFAULT_WRITE_BATCH,
                        help=f'keys per write batch (default {DEFAULT_WRITE_BATCH})')
    parser.add_argument('--verbose', action='store_true', help='debug logging')
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format='%(asctime)s %(levelname)-7s %(message)s',
        datefmt='%H:%M:%S')

    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        logger.warning('interrupted -- already-written keys are durable, but '
                       'the rebuild is incomplete; re-run to finish.')
        return 130
    except Exception as exc:
        msg = str(exc).lower()
        if 'lock' in msg or 'in use' in msg or 'resource temporarily' in msg:
            logger.error('cannot open the database: %s', exc)
            logger.error('RocksDB/LevelDB allow a single writer -- stop the '
                         'indexer before running this script.')
            return 2
        logger.exception('rebuild failed: %s', exc)
        return 1


if __name__ == '__main__':
    sys.exit(main())
