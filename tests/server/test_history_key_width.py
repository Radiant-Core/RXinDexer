"""
Glyph history keys must hold a transaction position above 65,535.

A Radiant block can carry more than 65,535 transactions (mainnet block
443,603 does). The history key used to store the position in 16 bits, so a
token event that deep in a block raised ``struct.error`` and the rest of that
transaction's Glyph processing was skipped. Schema v5 stores it in 32 bits.

Covers:
- pack/unpack round trip, and key order across the old 16-bit boundary
- every history reader returns the wide position
- a dMint mint at a wide position records its history event
- the in-place v4 -> v5 migration: rows, undo records, idempotence, gating
"""

import contextlib
import struct
from unittest.mock import Mock

from tests.support import FakeEnv

from electrumx.lib.glyph import GlyphProtocol, GlyphTokenType
from electrumx.lib.util import decode_undo, encode_undo, pack_be_uint32
from electrumx.server.glyph_index import (
    CURRENT_SCHEMA_VERSION,
    GlyphDBKeys,
    GlyphEventType,
    GlyphIndex,
    GlyphTokenInfo,
    pack_history_key,
    pack_ref,
    pack_token_key,
    unpack_history_key,
)

WIDE = 70_000            # a position that does not fit in 16 bits
BIG_BLOCK = 443_603      # the mainnet block that first exposed this


# --------------------------------------------------------------------------- #
# Fakes (sorted + seek iteration and write_batch, like RocksDB)
# --------------------------------------------------------------------------- #

class _FakeBatch:
    def __init__(self, store):
        self._store = store

    def put(self, key, value):
        self._store[key] = value

    def delete(self, key):
        self._store.pop(key, None)


class _FakeUtxoDB:
    def __init__(self):
        self._store = {}

    def get(self, key):
        return self._store.get(key)

    def put(self, key, value):
        self._store[key] = value

    def iterator(self, prefix=b"", reverse=False, include_value=True, seek=None):
        items = [(k, v) for k, v in self._store.items() if k.startswith(prefix)]
        items.sort(key=lambda kv: kv[0], reverse=reverse)
        if seek:
            items = [(k, v) for k, v in items if k >= seek]
        if include_value:
            return iter(items)
        return iter([k for k, _v in items])

    @contextlib.contextmanager
    def write_batch(self):
        yield _FakeBatch(self._store)


class _FakeDB:
    def __init__(self):
        self.utxo_db = _FakeUtxoDB()
        self.db_height = 1000


def _make_index():
    db = _FakeDB()
    return GlyphIndex(db, FakeEnv()), db.utxo_db._store


def _ref(byte=0xAB):
    return pack_ref(bytes([byte]) * 32, 0)


def _txid(n):
    return bytes([n]) * 32


def _v4_history_key(ref, height, tx_idx):
    """The key layout schema v4 wrote: a 2-byte position."""
    return (GlyphDBKeys.HISTORY + ref +
            struct.pack('>I', height) + struct.pack('>H', tx_idx))


# --------------------------------------------------------------------------- #
# Key layout
# --------------------------------------------------------------------------- #

class TestHistoryKey:
    def test_position_above_16_bits_round_trips(self):
        key = pack_history_key(_ref(), BIG_BLOCK, WIDE)
        assert unpack_history_key(key) == (BIG_BLOCK, WIDE)

    def test_largest_position_round_trips(self):
        key = pack_history_key(_ref(), BIG_BLOCK, 0xFFFFFFFF)
        assert unpack_history_key(key) == (BIG_BLOCK, 0xFFFFFFFF)

    def test_key_order_follows_block_position(self):
        """History is served by a prefix scan, so byte order must be
        (height, position) order, also across the old 16-bit boundary."""
        ref = _ref()
        events = [(100, 1), (100, 255), (100, 256), (100, 65_535),
                  (100, 65_536), (100, WIDE), (100, 0xFFFFFFFF), (101, 0)]
        keys = [pack_history_key(ref, h, i) for h, i in events]
        assert sorted(keys) == keys


# --------------------------------------------------------------------------- #
# Readers
# --------------------------------------------------------------------------- #

class TestReadersReturnWidePosition:
    def _seed(self, store, ref, event_type, positions, extra=b''):
        for n, pos in enumerate(positions):
            store[pack_history_key(ref, BIG_BLOCK, pos)] = (
                bytes([event_type]) + _txid(n + 1) + extra)

    def test_token_history_legacy_shape(self):
        idx, store = _make_index()
        ref = _ref()
        self._seed(store, ref, GlyphEventType.TRANSFER, [65_535, 65_536, WIDE])
        rows = idx.get_token_history(ref)
        assert [(r['height'], r['tx_idx']) for r in rows] == [
            (BIG_BLOCK, 65_535), (BIG_BLOCK, 65_536), (BIG_BLOCK, WIDE)]

    def test_token_history_cursor_pages_across_the_16_bit_boundary(self):
        idx, store = _make_index()
        ref = _ref()
        self._seed(store, ref, GlyphEventType.TRANSFER, [65_535, 65_536, WIDE])
        seen, cursor = [], ''
        for _ in range(3):
            page = idx.get_token_history(ref, limit=1, cursor=cursor,
                                         _use_cursor=True)
            seen += [r['tx_idx'] for r in page['entries']]
            cursor = page['next_cursor']
        assert seen == [65_535, 65_536, WIDE]
        assert cursor is None

    def test_mint_history(self):
        idx, store = _make_index()
        ref = _ref()
        self._seed(store, ref, GlyphEventType.MINT, [WIDE],
                   extra=struct.pack('<Q', 50_000))
        mints = idx.get_mint_history(ref)['mints']
        assert [(m['height'], m['tx_idx'], m['minted_amount']) for m in mints] == [
            (BIG_BLOCK, WIDE, 50_000)]

    def test_token_burns(self):
        idx, store = _make_index()
        ref = _ref()
        self._seed(store, ref, GlyphEventType.BURN, [WIDE])
        burns = idx.get_token_burns(ref)['burns']
        assert [(b['height'], b['tx_idx']) for b in burns] == [(BIG_BLOCK, WIDE)]

    def test_token_trades(self):
        idx, store = _make_index()
        ref = _ref()
        self._seed(store, ref, GlyphEventType.TRANSFER, [WIDE])
        trades = idx.get_token_trades(ref)['trades']
        assert [(t['height'], t['tx_idx']) for t in trades] == [(BIG_BLOCK, WIDE)]


# --------------------------------------------------------------------------- #
# Write path
# --------------------------------------------------------------------------- #

class TestMintDeepInABlock:
    def test_mint_at_a_wide_position_records_its_history_event(self):
        """Before v5 this raised struct.error after the supply counters had
        been updated, and the block processor skipped the transaction."""
        idx, _store = _make_index()
        token_ref = b'\xaa' * 36
        contract_ref = b'\xcc' * 36
        token = GlyphTokenInfo()
        token.ref = token_ref
        token.protocols = [GlyphProtocol.GLYPH_FT, GlyphProtocol.GLYPH_DMINT]
        token.token_type = GlyphTokenType.DMINT
        token.total_supply = 21_000_000
        token.mined_supply = 0
        token.current_supply = 0
        token.mint_count = 0
        token.reward = 50
        idx.token_cache[token_ref] = token
        idx.token_height[token_ref] = 100

        output = Mock()
        output.value = 50
        output.pk_script = (b'\xd8' + contract_ref + b'\xd0' + token_ref +
                            b'\x00' * 20)
        tx = Mock()
        tx.outputs = [output]

        idx._process_mint(_txid(0xBB), tx, BIG_BLOCK, WIDE, token_ref, {})

        assert idx.token_cache[token_ref].mined_supply == 50
        assert len(idx.history_cache) == 1
        height, key, value = idx.history_cache[0]
        assert height == BIG_BLOCK
        assert unpack_history_key(key) == (BIG_BLOCK, WIDE)
        assert value[0] == GlyphEventType.MINT


# --------------------------------------------------------------------------- #
# v4 -> v5 migration
# --------------------------------------------------------------------------- #

class TestMigrate4To5:
    ROWS = [  # (ref byte, height, position)
        (0xA1, 100, 0),
        (0xA1, 100, 5),
        (0xA1, 100, 65_535),
        (0xA1, 101, 7),
        (0xB2, 100, 5),
    ]

    def _seed_v4(self, store):
        """A v4 database: 2-byte history rows, an unrelated row, an undo row."""
        for n, (b, height, pos) in enumerate(self.ROWS):
            store[_v4_history_key(_ref(b), height, pos)] = (
                bytes([GlyphEventType.TRANSFER]) + _txid(n + 1))
        self.token_key = pack_token_key(_ref(0xA1))
        store[self.token_key] = b'token-row'
        # Block 101 wrote one history row and changed the token row.
        self.undo_key = GlyphDBKeys.UNDO + pack_be_uint32(101)
        store[self.undo_key] = encode_undo([
            (_v4_history_key(_ref(0xA1), 101, 7), None),
            (self.token_key, b'token-row-before'),
        ])
        store[GlyphDBKeys.SCHEMA_VERSION] = bytes([4])

    def _history_rows(self, store):
        return {k: v for k, v in store.items()
                if k.startswith(GlyphDBKeys.HISTORY)}

    def test_schema_check_rewrites_every_history_row(self):
        idx, store = _make_index()
        self._seed_v4(store)

        idx._check_schema_version()

        assert store[GlyphDBKeys.SCHEMA_VERSION] == bytes([CURRENT_SCHEMA_VERSION])
        expected = {
            pack_history_key(_ref(b), height, pos):
                bytes([GlyphEventType.TRANSFER]) + _txid(n + 1)
            for n, (b, height, pos) in enumerate(self.ROWS)
        }
        assert self._history_rows(store) == expected
        assert store[self.token_key] == b'token-row'

    def test_history_reads_the_same_after_migration(self):
        idx, store = _make_index()
        self._seed_v4(store)
        idx._check_schema_version()
        rows = idx.get_token_history(_ref(0xA1))
        assert [(r['height'], r['tx_idx']) for r in rows] == [
            (100, 0), (100, 5), (100, 65_535), (101, 7)]

    def test_undo_records_follow_the_rows(self):
        """Otherwise a reorg just after the upgrade would delete a key that no
        longer exists and leave the migrated row behind."""
        idx, store = _make_index()
        self._seed_v4(store)
        idx._check_schema_version()

        assert decode_undo(store[self.undo_key]) == [
            (pack_history_key(_ref(0xA1), 101, 7), None),
            (self.token_key, b'token-row-before'),
        ]

        idx.backup(_FakeBatch(store), 101)

        assert pack_history_key(_ref(0xA1), 101, 7) not in store
        assert pack_history_key(_ref(0xA1), 100, 5) in store
        assert store[self.token_key] == b'token-row-before'

    def test_migration_is_idempotent(self):
        """A run interrupted before the version stamp must be safe to repeat."""
        idx, store = _make_index()
        self._seed_v4(store)
        assert idx._migrate_4_to_5() == len(self.ROWS)
        after_first = dict(store)
        assert idx._migrate_4_to_5() == 0
        assert store == after_first

    def test_migration_pages_through_many_rows(self):
        idx, store = _make_index()
        ref = _ref(0xC3)
        count = 12_001          # more than two pages
        for pos in range(count):
            store[_v4_history_key(ref, 100, pos)] = b'\x02' + _txid(1)
        assert idx._migrate_4_to_5() == count
        rows = self._history_rows(store)
        assert len(rows) == count
        assert sorted(unpack_history_key(k) for k in rows) == [
            (100, pos) for pos in range(count)]

    def test_interrupted_run_is_finished_by_the_next_one(self):
        """State left by a run that stopped partway: some rows and one undo
        entry already rewritten, the rest and the version stamp not."""
        idx, store = _make_index()
        self._seed_v4(store)
        done = _ref(0xA1)
        store[pack_history_key(done, 100, 5)] = store.pop(
            _v4_history_key(done, 100, 5))
        store[self.undo_key] = encode_undo([
            (pack_history_key(done, 101, 7), None),
            (_v4_history_key(_ref(0xB2), 100, 5), None),
        ])

        idx._check_schema_version()

        assert store[GlyphDBKeys.SCHEMA_VERSION] == bytes([CURRENT_SCHEMA_VERSION])
        assert sorted(self._history_rows(store)) == sorted(
            pack_history_key(_ref(b), height, pos)
            for b, height, pos in self.ROWS)
        assert decode_undo(store[self.undo_key]) == [
            (pack_history_key(done, 101, 7), None),
            (pack_history_key(_ref(0xB2), 100, 5), None),
        ]

    def test_cursor_issued_before_the_upgrade_still_resumes_in_place(self):
        """A v4 cursor is a raw 2-byte-position key. Read as a v5 seek key it
        sorts after the rest of its block, which would be skipped silently."""
        idx, store = _make_index()
        ref = _ref()
        for n, (height, pos) in enumerate([(100, p) for p in range(10)] + [(101, 0)]):
            store[pack_history_key(ref, height, pos)] = (
                bytes([GlyphEventType.TRANSFER]) + _txid(n + 1))
        v4_cursor = idx._encode_cursor(_v4_history_key(ref, 100, 5))

        page = idx.get_token_history(ref, cursor=v4_cursor, _use_cursor=True)

        assert [(r['height'], r['tx_idx']) for r in page['entries']] == [
            (100, 5), (100, 6), (100, 7), (100, 8), (100, 9), (101, 0)]

    def test_fresh_database_needs_no_migration(self):
        idx, store = _make_index()
        idx._check_schema_version()
        assert store[GlyphDBKeys.SCHEMA_VERSION] == bytes([CURRENT_SCHEMA_VERSION])
        assert CURRENT_SCHEMA_VERSION >= 5
