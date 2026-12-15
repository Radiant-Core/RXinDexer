#!/usr/bin/env python3
"""Repair AD (display address) keys in the analytics index.

WHY THIS EXISTS
---------------
``AnalyticsIndex._backfill_impl`` walks the UTXO keyspace (``b'u' + hashX + ...``)
whose rows carry only an 8-byte amount -- no scriptPubKey.  With no script to
decode it writes a placeholder display value::

    chunk_display[display_key] = hashX.hex().encode()

``process_block`` would write the correctly decoded base58 address, but it only
does so when the key is *absent*::

    if display and self.db.utxo_db.get(display_key) is None and ...

A placeholder is not ``None``, so the guard never passes again and the address
stays unresolved forever.  ``get_top_addresses`` then returns that placeholder as
``address``, indistinguishable from its own ``else hashX.hex()`` fallback, so the
rich list reports hashX strings instead of addresses for every address that held
a UTXO when the backfill ran.

This script repairs them the only way the data allows: for each target hashX it
takes one of its UTXOs, resolves the funding transaction through the daemon,
reads the scriptPubKey at that output index, and decodes it with the index's own
``_display_text`` so the result is byte-identical to what live indexing writes.

Only missing keys and exact placeholders are touched.  An AD key already holding
a real decoded address is never overwritten.

USAGE
-----
The script needs the same environment as the server (DB_DIRECTORY, DAEMON_URL,
COIN, NET, DB_ENGINE), the same venv, and the same user -- and the indexer must
be stopped, because RocksDB/LevelDB allow a single writer.

Easiest route is the companion wrapper, which reads the unit's own environment
so nothing has to be retyped::

    sudo scripts/repair_display_addresses.sh            # dry run
    sudo scripts/repair_display_addresses.sh --write    # persist

It stops rxindexer, runs the repair, and starts it again (even on failure).

Manual equivalent, matching the stock unit (User=rxindexer,
EnvironmentFile=/opt/RXinDexer/rxindexer.env)::

    sudo systemctl stop rxindexer

    cd /opt/RXinDexer
    sudo -u rxindexer env $(grep -vE '^\\s*(#|$)' rxindexer.env | xargs -d '\\n') \\
        venv/bin/python scripts/repair_display_addresses.py

    sudo systemctl start rxindexer

Run it as **rxindexer**, not root.  The service runs as that user, so root-owned
SST files left in DB_DIRECTORY stop the service from restarting.

Options::

    --write        persist changes (default is a dry run that writes nothing)
    --top N        repair the top N addresses by balance (default 10,500)
    --all          repair every broken address, not just the top N
                   (slow: one UTXO-index seek per address)
    --verbose      debug logging

Run as the same user that owns DB_DIRECTORY.  Running as root against a
directory owned by another user leaves root-owned SST files behind and the
service then fails to start.
"""

import argparse
import asyncio
import heapq
import logging
import os
import struct
import sys
import time
from types import SimpleNamespace
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from electrumx.lib.hash import hash_to_hex_str  # noqa: E402
from electrumx.server.analytics_index import AnalyticsDBKeys, AnalyticsIndex  # noqa: E402
from electrumx.server.daemon import Daemon  # noqa: E402
from electrumx.server.db import DB  # noqa: E402
from electrumx.server.env import Env  # noqa: E402

# Keep each getrawtransaction vector well inside the daemon's work queue.
DEFAULT_RPC_BATCH = 100
# AD keys written per write_batch.
DEFAULT_WRITE_BATCH = 2000
# Default repair depth: matches TOP_ADDRESSES_POOL_SIZE, the deepest page the
# REST rich list can serve.
DEFAULT_TOP = 10_500

logger = logging.getLogger('repair-ad')


def _is_placeholder(value: Optional[bytes], hashX: bytes) -> bool:
    """True when the stored display is absent or the backfill's hashX stand-in.

    Anything else is a real decoded address and is left alone.
    """
    if value is None:
        return True
    return value == hashX.hex().encode()


def collect_targets(db, top: Optional[int]) -> Tuple[List[bytes], int, int]:
    """Return (hashX needing repair, total addresses seen, already-good count).

    Mirrors ``_refresh_top_pool``: a bounded min-heap over the AB keyspace, so
    memory stays O(top) rather than O(addresses).  With ``top=None`` every
    address with a positive balance is considered.
    """
    prefix = AnalyticsDBKeys.BALANCE
    heap: List[Tuple[int, bytes]] = []
    unbounded: List[Tuple[int, bytes]] = []
    total = 0

    for key, raw in db.utxo_db.iterator(prefix=prefix):
        amount = struct.unpack('<Q', raw)[0]
        if amount <= 0:
            continue
        total += 1
        entry = (amount, key[2:])
        if top is None:
            unbounded.append(entry)
        elif len(heap) < top:
            heapq.heappush(heap, entry)
        elif amount > heap[0][0]:
            heapq.heapreplace(heap, entry)

    pool = unbounded if top is None else heap
    pool.sort(key=lambda t: t[0], reverse=True)

    targets: List[bytes] = []
    already_ok = 0
    for _amount, hashX in pool:
        stored = db.utxo_db.get(AnalyticsDBKeys.DISPLAY + hashX)
        if _is_placeholder(stored, hashX):
            targets.append(hashX)
        else:
            already_ok += 1

    return targets, total, already_ok


def find_utxo(db, hashX: bytes) -> Optional[Tuple[int, int]]:
    """Return (tx_num, tx_pos) of any one UTXO held by hashX.

    Key layout matches ``_backfill_impl``: b'u' + hashX + tx_hash_prefix +
    tx_pos(4) + tx_num(5).
    """
    for db_key, _db_value in db.utxo_db.iterator(prefix=b'u' + hashX):
        try:
            tx_pos = struct.unpack('<I', db_key[-9:-5])[0]
            tx_num = struct.unpack('<Q', db_key[-5:] + bytes(3))[0]
        except struct.error:
            continue
        return tx_num, tx_pos
    return None


async def resolve_scripts(daemon, coin, jobs: List[Tuple[bytes, str, int]],
                          rpc_batch: int) -> Dict[bytes, bytes]:
    """Fetch funding txs in batches and pull each output's scriptPubKey.

    jobs: (hashX, txid_hex, tx_pos).  Returns hashX -> pk_script.
    Transactions the daemon cannot serve are skipped, not fatal.
    """
    scripts: Dict[bytes, bytes] = {}
    failed_batches = 0

    for start in range(0, len(jobs), rpc_batch):
        chunk = jobs[start:start + rpc_batch]
        try:
            raw_txs = await daemon.getrawtransactions(
                [txid for _hashX, txid, _pos in chunk], replace_errs=True)
            failed_batches = 0
        except Exception as exc:
            failed_batches += 1
            # Whole batches failing back to back means the daemon connection
            # itself is broken, not individual transactions; retrying each one
            # would issue thousands of doomed calls before we found out.
            if failed_batches >= 3:
                raise RuntimeError(
                    f'daemon unreachable: {len(chunk)}-transaction batches '
                    f'failed {failed_batches} times in a row ({exc})') from exc
            logger.warning('batch at %d failed (%s); retrying individually',
                           start, exc)
            raw_txs = []
            for _hashX, txid, _pos in chunk:
                try:
                    one = await daemon.getrawtransactions([txid],
                                                          replace_errs=True)
                    raw_txs.append(one[0] if one else None)
                except Exception:
                    raw_txs.append(None)

        for (hashX, txid, tx_pos), raw in zip(chunk, raw_txs):
            if not raw:
                logger.debug('no raw tx for %s', txid)
                continue
            try:
                tx = coin.DESERIALIZER(raw).read_tx()
                scripts[hashX] = tx.outputs[tx_pos].pk_script
            except (IndexError, struct.error, ValueError) as exc:
                logger.debug('cannot read vout %d of %s: %s', tx_pos, txid, exc)

        attempted = min(start + rpc_batch, len(jobs))
        # Report what actually came back, not how far the loop has walked --
        # the two diverge precisely when something is wrong.
        logger.info('  resolved %d of %d attempted (%d total)',
                    len(scripts), attempted, len(jobs))

    return scripts


def decode_addresses(coin, scripts: Dict[bytes, bytes]) -> Dict[bytes, str]:
    """Decode scripts with the index's own _display_text.

    Called unbound against a stub holding only .coin, which is all it touches --
    so output is identical to what process_block stores, including its fallbacks.
    """
    stub = SimpleNamespace(coin=coin)
    decoded: Dict[bytes, str] = {}
    mismatched = 0

    for hashX, script in scripts.items():
        # Proof the script belongs to this hashX: hashX IS sha256(script)[:11].
        # This validates the whole chain -- UTXO row -> tx_num -> tx_hash ->
        # vout index -> script -- so a mis-parsed key or wrong output index
        # cannot silently write someone else's address against this balance.
        if coin.hashX_from_script(script) != hashX:
            mismatched += 1
            logger.debug('script does not hash to %s; skipping', hashX.hex())
            continue

        text = AnalyticsIndex._display_text(stub, script, hashX)
        # _display_text falls back to script.hex()/hashX.hex() for scripts it
        # cannot decode; writing those back would just re-create the problem.
        if text and text != hashX.hex() and text != script.hex():
            decoded[hashX] = text

    if mismatched:
        logger.warning('%d scripts did not hash to their hashX and were '
                       'skipped (run with --verbose to list them)', mismatched)

    return decoded


def write_addresses(db, decoded: Dict[bytes, str], write_batch: int) -> int:
    """Persist AD keys, re-checking each one is still repairable first."""
    written = 0
    items = list(decoded.items())

    for start in range(0, len(items), write_batch):
        chunk = items[start:start + write_batch]
        with db.utxo_db.write_batch() as batch:
            for hashX, address in chunk:
                key = AnalyticsDBKeys.DISPLAY + hashX
                if not _is_placeholder(db.utxo_db.get(key), hashX):
                    continue  # a real address landed since we scanned
                batch.put(key, address.encode())
                written += 1
        logger.info('  wrote %d/%d display keys', written, len(items))

    return written


def close_db(db) -> None:
    """Release the DB handles.

    ``DB`` exposes no close() of its own -- open_for_serving() tears down by
    touching utxo_db and history directly, so mirror that here rather than
    leaving the exclusive lock held until interpreter exit.
    """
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

    try:
        # A wrong DB_DIRECTORY does not fail loudly: _open_dbs() treats an empty
        # path as a brand-new database, creates it, and we would then "repair"
        # nothing while leaving a stray meta/ behind. A synced index is many
        # blocks deep, so refuse anything that is not.
        if db.db_height <= 0:
            logger.error('database at %s reports height %d -- it is empty or '
                         'newly created.', env.db_dir, db.db_height)
            logger.error('check DB_DIRECTORY points at the live index.')
            return 2
        logger.info('opened index at %s (height %d)', env.db_dir, db.db_height)

        scope = 'all addresses' if args.all else f'top {args.top:,}'
        logger.info('scanning balance keyspace (%s)...', scope)
        targets, total, already_ok = collect_targets(
            db, None if args.all else args.top)

        logger.info('addresses with a balance: %d', total)
        logger.info('already holding a decoded address: %d', already_ok)
        logger.info('needing repair: %d', len(targets))

        if not targets:
            logger.info('nothing to do.')
            return 0

        logger.info('locating one UTXO per address...')
        jobs: List[Tuple[bytes, str, int]] = []
        orphaned = 0
        for hashX in targets:
            found = find_utxo(db, hashX)
            if found is None:
                orphaned += 1
                continue
            tx_num, tx_pos = found
            tx_hash, _height = db.fs_tx_hash(tx_num)
            if tx_hash is None:
                orphaned += 1
                continue
            jobs.append((hashX, hash_to_hex_str(tx_hash), tx_pos))

        if orphaned:
            logger.info('skipped %d with no resolvable UTXO', orphaned)
        logger.info('resolving %d funding transactions...', len(jobs))

        # Daemon builds its aiohttp session in __aenter__; constructed without
        # it, session stays None and every RPC dies on `self.session.post`.
        async with Daemon(env.coin, env.daemon_url) as daemon:
            scripts = await resolve_scripts(daemon, env.coin, jobs,
                                            args.rpc_batch)

        if jobs and not scripts:
            logger.error('resolved 0 of %d funding transactions -- nothing to '
                         'decode.', len(jobs))
            logger.error('check DAEMON_URL is reachable and the node has '
                         'txindex enabled.')
            return 3

        decoded = decode_addresses(env.coin, scripts)

        logger.info('decoded %d addresses (%d scripts were undecodable)',
                    len(decoded), len(scripts) - len(decoded))

        for hashX, address in list(decoded.items())[:5]:
            logger.info('  sample: %s -> %s', hashX.hex(), address)

        if not args.write:
            logger.info('')
            logger.info('DRY RUN -- nothing written. Re-run with --write to '
                        'persist %d display addresses.', len(decoded))
            return 0

        logger.info('writing %d display keys...', len(decoded))
        written = write_addresses(db, decoded, args.write_batch)
        logger.info('wrote %d display keys in %.1fs',
                    written, time.monotonic() - started)
        logger.info('rich list will reflect this within '
                    'ANALYTICS_TOP_SCAN_TTL (default 120s) of the next request.')
        return 0
    finally:
        close_db(db)


def main() -> int:
    parser = argparse.ArgumentParser(
        description='Repair placeholder AD (display address) keys.')
    parser.add_argument('--top', type=int, default=DEFAULT_TOP,
                        help=f'repair the top N addresses by balance '
                             f'(default {DEFAULT_TOP}, the deepest rich-list page)')
    parser.add_argument('--all', action='store_true',
                        help='repair every address, not just the top N')
    parser.add_argument('--write', action='store_true',
                        help='persist changes (default is a dry run)')
    parser.add_argument('--rpc-batch', type=int, default=DEFAULT_RPC_BATCH,
                        help=f'transactions per daemon batch (default {DEFAULT_RPC_BATCH})')
    parser.add_argument('--write-batch', type=int, default=DEFAULT_WRITE_BATCH,
                        help=f'AD keys per write batch (default {DEFAULT_WRITE_BATCH})')
    parser.add_argument('--verbose', action='store_true', help='debug logging')
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format='%(asctime)s %(levelname)-7s %(message)s',
        datefmt='%H:%M:%S')

    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        logger.warning('interrupted -- already-written keys are durable; '
                       're-run to continue.')
        return 130
    except Exception as exc:
        msg = str(exc).lower()
        if 'lock' in msg or 'in use' in msg or 'resource temporarily' in msg:
            logger.error('cannot open the database: %s', exc)
            logger.error('RocksDB/LevelDB allow a single writer -- stop the '
                         'indexer before running this script.')
            return 2
        logger.exception('repair failed: %s', exc)
        return 1


if __name__ == '__main__':
    sys.exit(main())
