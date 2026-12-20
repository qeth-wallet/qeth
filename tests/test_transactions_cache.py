"""Tests for qeth.transactions_cache — disk persistence for past txs."""

import threading

import pytest

from qeth.transactions import Transaction
from qeth.transactions_cache import AsyncTransactionSaver, TransactionCache, merge_txs


def _tx(hash_suffix: str = "ab", **kw) -> Transaction:
    defaults = dict(
        chain_id=1,
        hash="0x" + hash_suffix * 32,
        block_number=25_000_000,
        timestamp=1_779_618_611,
        nonce=10,
        from_addr="0x7a16ff8270133f063aab6c9977183d9e72835428",
        to_addr="0xdac17f958d2ee523a2206206994597c13d831ec7",
        value_wei=0,
        gas_used=63_197,
        gas_price_wei=103_828_909,
        method_id="0xa9059cbb",
        input_data="0xa9059cbb",
        success=True,
    )
    defaults.update(kw)
    return Transaction(**defaults)


ADDR = "0x7a16ff8270133f063aab6c9977183d9e72835428"


def test_save_load_round_trip(tmp_qeth):
    cache = TransactionCache()
    original = [
        _tx("ab", block_number=25_000_002, nonce=12),
        _tx("cd", block_number=25_000_001, nonce=11),
        _tx("ef", block_number=25_000_000, nonce=10),
    ]
    cache.save(1, ADDR, original)
    loaded = cache.load(1, ADDR)
    assert loaded is not None
    assert len(loaded) == 3
    assert [t.hash for t in loaded] == [t.hash for t in original]
    assert [t.block_number for t in loaded] == [t.block_number for t in original]


def test_pending_dropped_and_raw_signed_round_trip(tmp_qeth):
    # The local-only fields (pending / dropped / raw_signed) must
    # survive the disk round-trip so the watcher keeps its state across
    # restarts (a pending tx can re-broadcast; a dropped one stays dead).
    cache = TransactionCache()
    cache.save(1, ADDR, [
        _tx("ab", pending=True, raw_signed="0xdeadbeef", access_list_used=True),
        _tx("cd", dropped=True, success=True, pending=False, access_list_used=False),
    ])
    loaded = cache.load(1, ADDR)
    assert any(t.pending and t.raw_signed == "0xdeadbeef" for t in loaded)
    assert any(t.dropped and not t.pending for t in loaded)
    assert [tx.access_list_used for tx in loaded] == [True, False]
    assert [tx.access_list_used for tx in merge_txs([_tx("ab"), _tx("cd")], loaded)] == [True, False]


def test_load_returns_none_when_no_file(tmp_qeth):
    cache = TransactionCache()
    assert cache.load(1, "0x0000000000000000000000000000000000000000") is None


def test_load_returns_none_for_corrupt_json(tmp_qeth):
    cache = TransactionCache()
    p = cache._path(1, ADDR)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{ not valid json")
    assert cache.load(1, ADDR) is None


def test_load_skips_unparseable_rows_keeps_rest(tmp_qeth):
    cache = TransactionCache()
    p = cache._path(1, ADDR)
    p.parent.mkdir(parents=True, exist_ok=True)
    # Mix one good row with one schema-broken row (unknown field).
    p.write_text(
        '[{"chain_id": 1, "hash": "0xabcd", "block_number": 1,'
        ' "timestamp": 0, "nonce": 0, "from_addr": "", "to_addr": null,'
        ' "value_wei": 0, "gas_used": 0, "gas_price_wei": 0,'
        ' "method_id": "", "input_data": "0x", "success": true},'
        ' {"only": "garbage"}]'
    )
    loaded = cache.load(1, ADDR)
    assert loaded is not None
    assert len(loaded) == 1
    assert loaded[0].hash == "0xabcd"


def test_address_lowercased_on_disk_path(tmp_qeth):
    """Mixed-case input addresses resolve to the same file as their
    lowercased form — saving with one and loading with the other works."""
    cache = TransactionCache()
    cache.save(1, "0xABCDEF", [_tx("ab")])
    assert cache.load(1, "0xabcdef") is not None
    assert cache.load(1, "0xAbCdEf") is not None


def test_huge_wei_value_survives(tmp_qeth):
    """Wei values can exceed JS Number range; JSON should round-trip
    them as ints (the dataclass field is int)."""
    cache = TransactionCache()
    huge = 10**25
    cache.save(1, ADDR, [_tx("ab", value_wei=huge)])
    loaded = cache.load(1, ADDR)
    assert loaded[0].value_wei == huge


def test_chains_are_isolated(tmp_qeth):
    cache = TransactionCache()
    cache.save(1, ADDR, [_tx("aa")])
    cache.save(10, ADDR, [_tx("bb"), _tx("cc")])
    assert len(cache.load(1, ADDR)) == 1
    assert len(cache.load(10, ADDR)) == 2


# --- merge_txs -------------------------------------------------------------

class TestMergeTxs:
    def test_empty_inputs(self):
        assert merge_txs([], []) == []

    def test_only_new(self):
        a, b = _tx("aa", nonce=11), _tx("bb", nonce=10)
        assert merge_txs([a, b], []) == [a, b]

    def test_only_old(self):
        a, b = _tx("aa", nonce=11), _tx("bb", nonce=10)
        assert merge_txs([], [a, b]) == [a, b]

    def test_dedupes_by_hash(self):
        """A tx returned by both lists appears once. The version from
        ``new`` wins (so post-reorg corrections propagate cleanly)."""
        old_tx = _tx("aa", nonce=10, success=False)
        new_tx = _tx("aa", nonce=10, success=True)
        merged = merge_txs([new_tx], [old_tx])
        assert len(merged) == 1
        assert merged[0].success is True

    def test_extends_history_with_older_cached(self):
        """The whole point of merging: new fetch + older cached →
        union, so historical entries survive even after they fall out
        of the recent-N fetch window."""
        new = [_tx("a1", nonce=21), _tx("a2", nonce=20)]
        old = [_tx("o1", nonce=10), _tx("o2", nonce=5)]
        merged = merge_txs(new, old)
        hashes = [t.hash for t in merged]
        assert hashes == ["0x" + "a1" * 32, "0x" + "a2" * 32,
                          "0x" + "o1" * 32, "0x" + "o2" * 32]

    def test_interleaves_by_nonce(self):
        """If the new fetch's window starts above the cached one but
        they overlap on intermediate nonces, the result must still be
        sorted by nonce desc."""
        new = [_tx("n1", nonce=21), _tx("n2", nonce=15)]
        old = [_tx("o1", nonce=18), _tx("o2", nonce=12)]
        merged = merge_txs(new, old)
        assert [t.nonce for t in merged] == [21, 18, 15, 12]

    def test_intra_nonce_new_wins_via_stable_sort(self):
        """Within the same nonce (received-from-different-senders
        edge case), new fetch entries sort ahead of cached entries."""
        n = _tx("nn", nonce=10)
        o = _tx("oo", nonce=10)
        merged = merge_txs([n], [o])
        assert merged == [n, o]


# --- fast serializer + stdlib fallback -------------------------------------

def test_serialization_fallback_without_ujson(tmp_qeth, monkeypatch):
    # Force the stdlib-json path (a build without ujson) — same on-disk bytes,
    # so the cache round-trips, big uint256 wei included.
    import qeth.transactions_cache as tc
    monkeypatch.setattr(tc, "ujson", None)
    c = TransactionCache()
    txs = [_tx("a1", value_wei=2 ** 200), _tx("a2", nonce=11)]
    c.save(1, ADDR, txs)
    assert c.load(1, ADDR) == txs


# --- AsyncTransactionSaver (off-thread, coalesced persistence) -------------

@pytest.mark.real_tx_saver
def test_async_saver_writes_off_the_main_thread():
    main = threading.current_thread()
    seen = []
    saver = AsyncTransactionSaver(
        lambda cid, addr, txs: seen.append((threading.current_thread(), cid, addr, list(txs))))
    try:
        saver.submit(1, ADDR, [_tx("a1")])
        saver.flush()
        assert len(seen) == 1
        thread, cid, addr, txs = seen[0]
        assert thread is not main                    # the whole point: OFF the UI thread
        assert cid == 1 and addr == ADDR.lower() and len(txs) == 1
    finally:
        saver.close()


@pytest.mark.real_tx_saver
def test_async_saver_coalesces_a_burst_keeping_the_latest():
    started, release, writes = threading.Event(), threading.Event(), []

    def write(cid, addr, txs):
        if not writes:                               # hold the FIRST write open
            started.set()
            release.wait(1.0)
        writes.append(len(txs))

    saver = AsyncTransactionSaver(write)
    try:
        saver.submit(1, ADDR, [_tx("00")])           # kicks the (blocking) first write
        assert started.wait(1.0)                     # worker is inside write()
        for n in (2, 3, 7):                          # pile up behind it → coalesce
            saver.submit(1, ADDR, [_tx(f"{i:02x}") for i in range(n)])
        release.set()
        saver.flush()
        assert writes == [1, 7]                      # 4 submits → 2 writes, newest (7) wins
    finally:
        release.set()
        saver.close()


@pytest.mark.real_tx_saver
def test_async_saver_close_drains_then_ignores():
    done = []
    saver = AsyncTransactionSaver(lambda c, a, t: done.append(len(t)))
    saver.submit(1, ADDR, [_tx("a1"), _tx("a2")])
    saver.close()                                    # must flush the queued write first
    assert done == [2]
    saver.submit(1, ADDR, [_tx("a3")])               # no-op after close
    assert done == [2]
