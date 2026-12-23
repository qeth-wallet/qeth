"""Tests for TokensPlugin + TransactionsPlugin in isolation.

These instantiate each plugin against a stub host so the lifecycle
hooks can be driven without a full MainWindow. They lock in the
plugin contract: who owns what, who fires when, and what the
plugins do in response to lifecycle calls.
"""


import threading

import pytest
from PySide6.QtCore import Qt

from qeth.chains import DEFAULT_CHAINS
from qeth.plugins.tokens import TokensPlugin
from qeth.transactions import Transaction
from qeth.plugins.transactions import TransactionsPlugin


ETH = next(c for c in DEFAULT_CHAINS if c.chain_id == 1)
ADDR = "0x7a16ff8270133f063aab6c9977183d9e72835428"


class _StubHost:
    """Minimal Host-shaped stand-in. Tracks workers it would have
    started so tests can inspect them, but never actually starts
    them (each test's hermetic monkeypatching neutralizes ``run``).
    """
    def __init__(self, chain=ETH, address: str | None = None):
        self._chain = chain
        self.selected_address = address
        self.started_workers: list = []
        self.status_calls: list[tuple[str, int]] = []

    def current_chain(self):
        return self._chain

    def start_worker(self, worker):
        self.started_workers.append(worker)

    def token_info(self, chain_id, address):
        return None        # no curated entry — like a non-listed token

    def status_message(self, text: str, timeout_ms: int = 3000) -> None:
        self.status_calls.append((text, timeout_ms))


# --- TokensPlugin carry-forward -------------------------------------------

ARB = next(c for c in DEFAULT_CHAINS if c.chain_id == 42161)
USDC = "0xaf88d065e77c8cc2239327c5edb3a432268e5831"
OTHER = "0x" + "cd" * 20


class TestCarryForwardAbsent:
    """An inconclusive balance read must not drop an already-shown token.
    A token ABSENT from a multicall had its read fail (rate-limited
    upstream / lagging node) — not a real zero, which comes back
    explicitly — so its last-known balance is carried forward. A genuine
    zero (present in the result) still hides. The explorer-fallback path
    also prefers last-known over the explorer's stale value."""

    def _plugin_with_prev(self, tmp_qeth, prev_balance=1000):
        from qeth.plugins.tokens.wallet_cache import CachedToken, CachedWallet, WalletCache
        p = TokensPlugin.__new__(TokensPlugin)   # skip heavy __init__
        p._wallet_cache = WalletCache()
        p._wallet_cache.save(CachedWallet(
            chain_id=ARB.chain_id, address=ADDR,
            native_balance_wei=0, native_price_usd=None,
            native_balance_updated=0, native_price_updated=0,
            tokens=[CachedToken(
                contract=USDC, symbol="USDC", name="USD Coin", decimals=6,
                logo_uri=None, balance_raw=prev_balance, price_usd=None,
                balance_updated=0, price_updated=0,
            )],
        ))
        return p

    def test_absent_token_is_carried_forward(self, tmp_qeth):
        p = self._plugin_with_prev(tmp_qeth)
        raw: dict = {}                       # multicall omitted USDC (read failed)
        p._carry_forward_absent(ARB, ADDR, raw, [USDC])
        assert raw[USDC] == 1000             # kept its last-known balance

    def test_explicit_zero_is_not_overridden(self, tmp_qeth):
        p = self._plugin_with_prev(tmp_qeth)
        raw = {USDC: 0}                       # conclusive zero — genuinely emptied
        p._carry_forward_absent(ARB, ADDR, raw, [USDC])
        assert raw[USDC] == 0                 # left alone → row hides

    def test_explorer_fallback_prefers_last_known(self, tmp_qeth):
        p = self._plugin_with_prev(tmp_qeth)
        raw = {USDC: 5}                       # block explorer's stale value
        p._carry_forward_absent(ARB, ADDR, raw, [USDC], override_existing=True)
        assert raw[USDC] == 1000              # last-known wins over stale explorer

    def test_unknown_token_stays_absent(self, tmp_qeth):
        p = self._plugin_with_prev(tmp_qeth)
        raw = {}                              # OTHER was never shown before
        p._carry_forward_absent(ARB, ADDR, raw, [OTHER])
        assert raw == {}                      # nothing to carry forward

    def test_no_prior_cache_is_noop(self, tmp_qeth):
        from qeth.plugins.tokens.wallet_cache import WalletCache
        p = TokensPlugin.__new__(TokensPlugin)
        p._wallet_cache = WalletCache()       # nothing saved
        raw: dict = {}
        p._carry_forward_absent(ARB, ADDR, raw, [USDC])
        assert raw == {}


# --- TransactionsPlugin ----------------------------------------------------

def _tx_send(*, nonce: int):
    """A minimal sent Transaction (from ADDR) at a given nonce."""
    return Transaction(
        chain_id=1, hash="0x" + f"{nonce:064x}", block_number=1, timestamp=1,
        nonce=nonce, from_addr=ADDR, to_addr="0xbeef",
        value_wei=0, gas_used=0, gas_price_wei=0,
        method_id="", input_data="0x", success=True,
    )


class TestCoinsTooltip:
    """The transactions list's coins column is icon-only; its hover tooltip
    names the moved assets so USDC is distinguishable from USDT (issue #17)."""

    def _summary(self, out=(), inn=(), show_arrow=True):
        from qeth.plugins.transactions.tx_summary import Coin, TxSummary
        return TxSummary(
            "verb",
            tuple(Coin(s, None) for s in out),
            tuple(Coin(s, None) for s in inn),
            show_arrow=show_arrow,
        )

    def _tt(self, **kw):
        from qeth.plugins.transactions import TransactionListPanel
        return TransactionListPanel._coins_tooltip(self._summary(**kw))

    def test_swap_shows_out_arrow_in(self):
        assert self._tt(out=["USDC"], inn=["DAI"]) == "USDC → DAI"

    def test_send_only_out(self):
        assert self._tt(out=["USDC"]) == "Sent USDC"

    def test_receive_only_in(self):
        assert self._tt(inn=["DAI"]) == "Received DAI"

    def test_approval_names_the_token_without_arrow(self):
        assert self._tt(out=["USDC"], show_arrow=False) == "Approved USDC"

    def test_multiple_assets_are_listed(self):
        assert self._tt(out=["USDC", "WETH"], inn=["DAI"]) == "USDC, WETH → DAI"

    def test_empty_summary_is_blank(self):
        assert self._tt() == ""


def test_confirmation_feeds_incoming_token_to_notifier(qtbot, tmp_qeth):
    """A confirmed tx of ours feeds its receipt's incoming ERC-20 Transfers into
    the same on_transfer_seen path the ws watcher uses — so a swap's received
    token still notifies when the ws Transfer-log sub missed it — carrying
    tx_hash so the two sources dedup to one notification."""
    from types import SimpleNamespace
    from unittest.mock import Mock
    from qeth.plugins.transactions import TransactionsPlugin
    from qeth.tx_activity import TRANSFER_TOPIC0
    plugin = TransactionsPlugin()
    tokens = Mock()
    plugin.host = SimpleNamespace(
        plugin=lambda pid: tokens if pid == "tokens" else None)
    viewer = "0x7a16ff8270133f063aab6c9977183d9e72835428"
    other = "0x" + "11" * 20
    usdc = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
    log = {"topics": [TRANSFER_TOPIC0, "0x" + "00" * 12 + other[2:],
                      "0x" + "00" * 12 + viewer[2:]],
           "data": "0x" + f"{1000:064x}", "address": usdc,
           "transactionHash": "0xFEED", "logIndex": 2}
    chain = SimpleNamespace(chain_id=1, symbol="ETH", name="Ethereum")
    plugin._notify_receipt_transfers(chain, viewer, [log])
    tokens.on_transfer_seen.assert_called_once_with(
        chain, viewer, usdc, other, False, 1000, tx_hash="0xfeed")


class TestNonListedTokenSymbols:
    """A token outside every curated list still has an on-chain symbol(); the
    coins column must show it, not "?". Resolution order: curated list →
    on-chain metadata cache → symbols harvested from Blockscout tokentx."""

    PEPE = "0x6982508145454ce325ddbe47a25d4ec3d2311933"

    def _plugin(self, qtbot, tmp_qeth):
        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        return plugin, host

    def _act(self, symbol):
        from qeth.tx_activity import Activity, AssetLeg
        return Activity("swap", out=(AssetLeg(symbol, self.PEPE),), inn=())

    def test_fill_resolves_from_on_chain_metadata_cache(self, qtbot, tmp_qeth):
        plugin, _ = self._plugin(qtbot, tmp_qeth)
        plugin._token_meta.put_many(1, {self.PEPE: {"symbol": "PEPE",
                                                    "name": "Pepe",
                                                    "decimals": 18}})
        filled = plugin._fill_symbols(1, self._act("?"))
        assert filled.out[0].symbol == "PEPE"

    def test_fill_resolves_from_harvested_symbol_cache(self, qtbot, tmp_qeth):
        plugin, _ = self._plugin(qtbot, tmp_qeth)
        plugin._symbol_cache[(1, self.PEPE)] = "PEPE"
        filled = plugin._fill_symbols(1, self._act("?"))
        assert filled.out[0].symbol == "PEPE"

    def test_fill_leaves_a_known_symbol_untouched(self, qtbot, tmp_qeth):
        plugin, _ = self._plugin(qtbot, tmp_qeth)
        act = self._act("USDC")
        assert plugin._fill_symbols(1, act) is act     # unchanged → same object

    def test_unknown_contracts_lists_only_the_unresolvable(self, qtbot, tmp_qeth):
        plugin, _ = self._plugin(qtbot, tmp_qeth)
        plugin._symbol_cache[(1, self.PEPE)] = "PEPE"
        known = {"h1": self._act("?")}                  # resolvable → not listed
        assert plugin._unknown_symbol_contracts(1, known) == set()
        other = "0x" + "11" * 20
        from qeth.tx_activity import Activity, AssetLeg
        unknown = {"h2": Activity("swap", out=(AssetLeg("?", other),))}
        assert plugin._unknown_symbol_contracts(1, unknown) == {other}

    def test_on_chain_meta_caches_harvests_and_repaints(self, qtbot, tmp_qeth):
        plugin, _ = self._plugin(qtbot, tmp_qeth)
        key = (1, ADDR.lower())
        plugin._rendered_for = key
        # a cached activity stuck on "?" for PEPE
        plugin._activity_cache.update(1, ADDR.lower(), {"h1": self._act("?")})
        painted: list = []
        plugin._panel.set_activities = lambda m: painted.append(m)

        plugin._on_token_meta(1, {self.PEPE: {"symbol": "PEPE", "decimals": 18}})

        # cached + harvested for future receipt/sim legs
        assert plugin._token_meta.get(1, self.PEPE)["symbol"] == "PEPE"
        assert plugin._symbol_cache[(1, self.PEPE)] == "PEPE"
        # repainted, with the ticker now filled in
        assert painted and painted[0]["h1"].out[0].symbol == "PEPE"

    def test_kick_token_meta_skips_already_cached(self, qtbot, tmp_qeth):
        plugin, host = self._plugin(qtbot, tmp_qeth)
        plugin._token_meta.put_many(1, {self.PEPE: {"symbol": "PEPE",
                                                    "decimals": 18}})
        plugin._kick_token_meta(1, {self.PEPE})
        assert host.started_workers == []              # nothing to fetch

    def test_kick_token_meta_starts_a_worker_for_unknown(self, qtbot, tmp_qeth):
        from qeth.plugins.tokens import MetadataWorker
        plugin, host = self._plugin(qtbot, tmp_qeth)
        other = "0x" + "11" * 20
        plugin._kick_token_meta(1, {other})
        assert len(host.started_workers) == 1
        assert isinstance(host.started_workers[0], MetadataWorker)
        assert other in plugin._meta_inflight          # deduped on re-kick
        host.started_workers.clear()
        plugin._kick_token_meta(1, {other})
        assert host.started_workers == []              # already in flight


class TestTransactionsPlugin:
    def test_widget_returns_transaction_panel(self, qtbot, tmp_qeth):
        from qeth.plugins.transactions import TransactionListPanel
        plugin = TransactionsPlugin()
        w = plugin.widget()
        qtbot.addWidget(w)
        assert isinstance(w, TransactionListPanel)

    def test_account_change_to_none_clears_panel(self, qtbot, tmp_qeth):
        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        plugin._cache[(ETH.chain_id, ADDR.lower())] = [
            Transaction(
                chain_id=1, hash="0x" + "ab" * 32, block_number=1, timestamp=1,
                nonce=0, from_addr=ADDR, to_addr="0xbeef",
                value_wei=0, gas_used=0, gas_price_wei=0,
                method_id="", input_data="0x", success=True,
            )
        ]
        plugin.on_account_changed(ADDR)
        assert plugin.widget().table.rowCount() == 1
        plugin.on_account_changed(None)
        assert plugin.widget().table.rowCount() == 0

    def test_cached_account_renders_immediately(self, qtbot, tmp_qeth):
        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())

        plugin._cache[(ETH.chain_id, ADDR.lower())] = [
            Transaction(
                chain_id=1, hash="0x" + "ab" * 32, block_number=1, timestamp=1,
                nonce=0, from_addr=ADDR,
                to_addr="0xbeefbeefbeefbeefbeefbeefbeefbeefbeefbeef",
                value_wei=10**18, gas_used=0, gas_price_wei=0,
                method_id="", input_data="0x", success=True,
            )
        ]
        plugin.on_account_changed(ADDR)
        # Cached → rendered immediately without a worker fetch (plugin
        # not active in this test, so no fetch should fire anyway).
        assert plugin.widget().table.rowCount() == 1

    def test_loads_from_disk_cache_on_account_change(self, qtbot, tmp_qeth):
        """First-time selection of an address with no in-memory entry
        should hydrate from the disk cache and render immediately —
        this is the anti-flicker behaviour that motivated the cache."""
        from qeth.transactions_cache import TransactionCache
        prewritten = [
            Transaction(
                chain_id=1, hash="0x" + "ab" * 32, block_number=10,
                timestamp=1, nonce=0, from_addr=ADDR,
                to_addr="0xbeefbeefbeefbeefbeefbeefbeefbeefbeefbeef",
                value_wei=10**18, gas_used=0, gas_price_wei=0,
                method_id="", input_data="0x", success=True,
            )
        ]
        TransactionCache().save(ETH.chain_id, ADDR, prewritten)

        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())

        # No in-memory cache, no fetch yet — but the disk cache should
        # populate the panel synchronously.
        plugin.on_account_changed(ADDR)
        assert plugin.widget().table.rowCount() == 1
        # And the in-memory cache should now hold the hydrated entries.
        assert (ETH.chain_id, ADDR.lower()) in plugin._cache

    def test_fetched_results_merge_with_cached_history(self, qtbot, tmp_qeth):
        """A new fetch only returns the most-recent window. The plugin
        should merge it with anything older the cache holds, so the
        displayed list grows over time rather than being truncated to
        the latest 50."""
        from qeth.transactions_cache import TransactionCache
        old_history = [
            Transaction(
                chain_id=1, hash="0x" + "11" * 32, block_number=5,
                timestamp=1, nonce=0, from_addr=ADDR, to_addr="0xbeef",
                value_wei=0, gas_used=0, gas_price_wei=0,
                method_id="", input_data="0x", success=True,
            )
        ]
        TransactionCache().save(ETH.chain_id, ADDR, old_history)

        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        # Hydrate in-memory cache from disk.
        plugin.on_account_changed(ADDR)

        # Simulate a fresh fetch returning a newer transaction only.
        new_only = [
            Transaction(
                chain_id=1, hash="0x" + "22" * 32, block_number=10,
                timestamp=2, nonce=1, from_addr=ADDR, to_addr="0xbeef",
                value_wei=0, gas_used=0, gas_price_wei=0,
                method_id="", input_data="0x", success=True,
            )
        ]
        plugin._on_page_fetched(
            ETH.chain_id, ADDR.lower(), 1, new_only, True,
        )

        merged = plugin._cache[(ETH.chain_id, ADDR.lower())]
        # Both entries present, newer first.
        assert [t.hash for t in merged] == [new_only[0].hash, old_history[0].hash]
        # And the disk reflects the merged state.
        reloaded = TransactionCache().load(ETH.chain_id, ADDR)
        assert [t.hash for t in reloaded] == [new_only[0].hash, old_history[0].hash]

    def test_background_fetch_seeds_disk_before_render(self, qtbot, tmp_qeth):
        """A background fetch (the nonce poll detecting an external send) can
        land before the view is ever rendered — i.e. with no in-memory cache
        entry yet. It must seed from disk first, otherwise it replaces the full
        on-disk history with just this page in memory and shadows it for the
        rest of the session (the symptom: a just-sent tx shows as the only row
        even though the wallet has history)."""
        from qeth.transactions_cache import TransactionCache
        old_history = [
            Transaction(
                chain_id=1, hash="0x" + "11" * 32, block_number=5,
                timestamp=1, nonce=0, from_addr=ADDR, to_addr="0xbeef",
                value_wei=0, gas_used=0, gas_price_wei=0,
                method_id="", input_data="0x", success=True,
            )
        ]
        TransactionCache().save(ETH.chain_id, ADDR, old_history)

        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())

        # NOTE: no on_account_changed() — the fetch arrives before any render,
        # so the in-memory cache is still empty.
        assert (ETH.chain_id, ADDR.lower()) not in plugin._cache
        new_only = [
            Transaction(
                chain_id=1, hash="0x" + "22" * 32, block_number=10,
                timestamp=2, nonce=1, from_addr=ADDR, to_addr="0xbeef",
                value_wei=0, gas_used=0, gas_price_wei=0,
                method_id="", input_data="0x", success=True,
            )
        ]
        plugin._on_page_fetched(ETH.chain_id, ADDR.lower(), 1, new_only, True)

        merged = plugin._cache[(ETH.chain_id, ADDR.lower())]
        # The disk history must survive — not be replaced by just the new page.
        assert [t.hash for t in merged] == [new_only[0].hash, old_history[0].hash]
        reloaded = TransactionCache().load(ETH.chain_id, ADDR)
        assert [t.hash for t in reloaded] == [new_only[0].hash, old_history[0].hash]

    def test_fetched_results_get_persisted(self, qtbot, tmp_qeth):
        from qeth.transactions_cache import TransactionCache
        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())

        fetched = [
            Transaction(
                chain_id=1, hash="0x" + "cd" * 32, block_number=11,
                timestamp=2, nonce=1, from_addr=ADDR,
                to_addr="0xbeef", value_wei=0, gas_used=0,
                gas_price_wei=0, method_id="", input_data="0x",
                success=True,
            )
        ]
        plugin._on_page_fetched(
            ETH.chain_id, ADDR.lower(), 1, fetched, True,
        )

        # On disk now — a fresh TransactionCache instance can read it.
        reloaded = TransactionCache().load(ETH.chain_id, ADDR)
        assert reloaded is not None
        assert len(reloaded) == 1
        assert reloaded[0].hash == fetched[0].hash

    @pytest.mark.real_tx_saver
    def test_fetched_page_persists_off_the_main_thread(self, qtbot, tmp_qeth):
        # The scroll hang was a big-cache save on the MAIN thread in
        # _on_page_fetched. It must now persist off-thread (real saver, not the
        # conftest sync patch) — otherwise scrolling a busy wallet freezes.
        from qeth.transactions_cache import TransactionCache
        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        main = threading.current_thread()
        save_threads = []
        real = plugin._disk_cache

        class _RecCache:
            def save(self, cid, a, txs):
                save_threads.append(threading.current_thread())
                real.save(cid, a, txs)

            def load(self, cid, a):
                return real.load(cid, a)

        plugin._disk_cache = _RecCache()          # the saver's lambda reads this at write time
        fetched = [Transaction(
            chain_id=1, hash="0x" + "cd" * 32, block_number=11, timestamp=2,
            nonce=1, from_addr=ADDR, to_addr="0xbeef", value_wei=0, gas_used=0,
            gas_price_wei=0, method_id="", input_data="0x", success=True)]
        plugin._on_page_fetched(ETH.chain_id, ADDR.lower(), 1, fetched, True)
        plugin._saver.flush()                     # wait for the off-thread write
        assert save_threads and main not in save_threads   # persisted, but NOT on the UI thread
        assert TransactionCache().load(ETH.chain_id, ADDR)[0].hash == fetched[0].hash
        plugin.shutdown()

    def test_is_full_history(self):
        """Cache completeness is derived from the data itself: sent
        nonces are strictly monotonic per sender, so nonce 0 present
        + contiguous range = the entire outgoing history."""
        from qeth.plugins.transactions import _is_full_history

        def _t(n):
            return Transaction(
                chain_id=1, hash="0x" + format(n, "064x"),
                block_number=n, timestamp=n, nonce=n,
                from_addr=ADDR, to_addr="0xfeed",
                value_wei=0, gas_used=0, gas_price_wei=0,
                method_id="", input_data="0x", success=True,
            )

        assert _is_full_history([]) is False
        # Has nonce 0 and contiguous → complete.
        assert _is_full_history([_t(0), _t(1), _t(2)]) is True
        assert _is_full_history([_t(0)]) is True
        # Missing nonce 0 (older history missing) → incomplete.
        assert _is_full_history([_t(5), _t(6), _t(7)]) is False
        # Gap in the middle → incomplete.
        assert _is_full_history([_t(0), _t(1), _t(3)]) is False

    def test_worker_filters_to_sent_only_by_default(self, qtbot, tmp_qeth):
        """Sent-only is the right default — received txs carry the
        sender's nonce, which would interleave non-monotonically with
        the wallet's own nonces and break the sort-by-nonce order."""
        from qeth.plugins.transactions import TransactionsWorker

        def _mk(hash_suffix: str, sender: str, nonce: int) -> Transaction:
            return Transaction(
                chain_id=1, hash="0x" + hash_suffix * 32,
                block_number=nonce, timestamp=nonce, nonce=nonce,
                from_addr=sender.lower(),
                to_addr="0xfeedfeedfeedfeedfeedfeedfeedfeedfeedfeed",
                value_wei=0, gas_used=0, gas_price_wei=0,
                method_id="", input_data="0x", success=True,
            )

        rows = [
            _mk("aa", ADDR, 100),               # sent by us
            _mk("bb", "0xstrangeaddress1", 7),  # received
            _mk("cc", "0xstrangeaddress2", 3),  # received
        ]

        class _Source:
            def supports(self, _c):
                return True

            def list_transactions(self, _c, _a, page=1, limit=50, before_block=None):
                return rows

        emitted: list[tuple] = []
        worker = TransactionsWorker(_Source(), ETH, ADDR, page=1)
        worker.fetched.connect(
            lambda cid, addr, idx, txs, more: emitted.append(
                (cid, addr, idx, list(txs), more)
            )
        )
        worker.run()

        assert len(emitted) == 1
        cid, addr, idx, txs, more = emitted[0]
        # Only the sent row survives the filter.
        assert [t.hash for t in txs] == ["0x" + "aa" * 32]
        assert (cid, addr, idx) == (1, ADDR.lower(), 1)

    def test_worker_filter_can_be_disabled(self, qtbot, tmp_qeth):
        from qeth.plugins.transactions import TransactionsWorker

        def _mk(suffix, sender):
            return Transaction(
                chain_id=1, hash="0x" + suffix * 32, block_number=1,
                timestamp=1, nonce=1, from_addr=sender.lower(),
                to_addr="0xfeed", value_wei=0, gas_used=0,
                gas_price_wei=0, method_id="", input_data="0x",
                success=True,
            )

        rows = [_mk("aa", ADDR), _mk("bb", "0xother")]

        class _Source:
            def supports(self, _c):
                return True

            def list_transactions(self, _c, _a, page=1, limit=50, before_block=None):
                return rows

        emitted = []
        worker = TransactionsWorker(
            _Source(), ETH, ADDR, page=1, sent_only=False,
        )
        worker.fetched.connect(
            lambda _c, _a, _i, txs, _m: emitted.append(list(txs))
        )
        worker.run()

        # Filter off → both rows pass through unchanged.
        assert len(emitted[0]) == 2

    def test_initial_open_renders_bounded_window(self, qtbot, tmp_qeth):
        """First activation materialises only the first
        ``INITIAL_VISIBLE`` cached rows onto the table — full
        repaints on caches with thousands of entries used to
        freeze the main thread for ~900 ms on busy wallets. The
        rest stays in the in-memory cache for scroll-to-bottom
        to reveal."""
        from qeth.transactions_cache import TransactionCache
        big = [
            Transaction(
                chain_id=1, hash="0x" + format(i, "064x"),
                block_number=i, timestamp=i, nonce=i,
                from_addr=ADDR, to_addr="0xfeed",
                value_wei=0, gas_used=0, gas_price_wei=0,
                method_id="", input_data="0x", success=True,
            )
            for i in range(1000)
        ]
        TransactionCache().save(ETH.chain_id, ADDR, big)

        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        plugin.on_account_changed(ADDR)

        # Cache hydrated fully; only INITIAL_VISIBLE rendered.
        key = (ETH.chain_id, ADDR.lower())
        assert len(plugin._cache[key]) == 1000
        assert plugin.widget().table.rowCount() == plugin.INITIAL_VISIBLE
        assert plugin._displayed_count[key] == plugin.INITIAL_VISIBLE

    def test_scroll_bottom_reveals_more_cache_before_network(
        self, qtbot, tmp_qeth,
    ):
        """When the displayed window is narrower than the cached
        list, scroll-to-bottom must reveal more cached rows
        in-memory before issuing any network call. Only once the
        cache is fully revealed does the load-older-from-network
        path engage."""
        from qeth.transactions_cache import TransactionCache
        big = [
            Transaction(
                chain_id=1, hash="0x" + format(i, "064x"),
                block_number=i, timestamp=i, nonce=i,
                from_addr=ADDR, to_addr="0xfeed",
                value_wei=0, gas_used=0, gas_price_wei=0,
                method_id="", input_data="0x", success=True,
            )
            for i in range(1000)
        ]
        TransactionCache().save(ETH.chain_id, ADDR, big)

        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        plugin.on_account_changed(ADDR)

        key = (ETH.chain_id, ADDR.lower())
        # Track network calls — the cache-reveal path must NOT
        # cause any. We monkey-patch _fetch_page on the instance.
        calls: list = []

        def _fake_fetch(k, addr, page, walk_on_overlap=False, before_block=None):
            calls.append((k, addr, page))
        plugin._fetch_page = _fake_fetch

        # Reveal more from cache: 200 → 400, no network call.
        plugin._on_scroll_bottom()
        assert plugin._displayed_count[key] == 400
        assert plugin.widget().table.rowCount() == 400
        assert calls == []

        # Keep revealing until cache is fully displayed.
        while plugin._displayed_count[key] < 1000:
            plugin._on_scroll_bottom()
        assert plugin.widget().table.rowCount() == 1000
        assert calls == []

        # Now that cache is exhausted, next scroll goes to network.
        plugin._on_scroll_bottom()
        assert len(calls) == 1

    def test_external_send_detected_by_nonce_refetches(self, qtbot, tmp_qeth):
        """An on-chain nonce beyond our highest cached nonce means a tx was
        sent from another client — re-fetch page 1 (clearing the
        'exhausted' short-circuit) to pull it in."""
        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        key = (ETH.chain_id, ADDR.lower())
        # We hold a "complete" history up to nonce 4 and think we're done.
        plugin._cache[key] = [_tx_send(nonce=n) for n in range(5)]
        plugin._exhausted.add(key)
        calls: list = []
        plugin._fetch_page = lambda k, a, page, **kw: calls.append((k, a, page))

        # Chain says 6 txs sent (nonces 0..5) → nonce 5 is new.
        plugin._on_external_nonce(key, 6)
        assert key not in plugin._exhausted        # short-circuit lifted
        assert calls == [(key, ADDR, 1)]           # page-1 re-fetch kicked

    def test_no_refetch_when_nonce_matches_history(self, qtbot, tmp_qeth):
        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        key = (ETH.chain_id, ADDR.lower())
        plugin._cache[key] = [_tx_send(nonce=n) for n in range(5)]  # 0..4
        plugin._exhausted.add(key)
        calls: list = []
        plugin._fetch_page = lambda k, a, page, **kw: calls.append(1)
        plugin._on_external_nonce(key, 5)          # count 5 → last sent = 4 = our max
        assert calls == []                         # nothing new
        assert key in plugin._exhausted            # untouched

    def test_activation_kicks_immediate_nonce_check(self, qtbot, tmp_qeth):
        """Opening the tab must nonce-check *now*, not wait for the 30s
        timer — otherwise a complete-looking cache that's missing a tx
        sent elsewhere stays stale until the first tick."""
        from qeth.plugins.transactions import NonceCheckWorker
        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        # A "complete" history (0..2) so the _is_full_history short-circuit
        # would otherwise skip the fetch entirely.
        plugin._cache[(ETH.chain_id, ADDR.lower())] = [
            _tx_send(nonce=n) for n in range(3)
        ]
        host.started_workers.clear()
        plugin.on_activated()
        assert any(isinstance(w, NonceCheckWorker)
                   for w in host.started_workers)

    def test_nonce_poll_skips_when_no_account_or_error(self, qtbot, tmp_qeth):
        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        key = (ETH.chain_id, ADDR.lower())
        plugin._cache[key] = [_tx_send(nonce=0)]
        calls: list = []
        plugin._fetch_page = lambda *a, **kw: calls.append(1)
        plugin._nonce_in_flight.add(key)
        plugin._on_external_nonce(key, None)       # error result → no-op
        assert calls == [] and key not in plugin._nonce_in_flight

    def test_failed_fetch_keeps_known_rows_on_screen(self, qtbot, tmp_qeth):
        """A rate-limited explorer (HTTP 429) must not blank the history we
        already hold — the rows stay, with a notice under them."""
        from qeth.transactions_cache import TransactionCache
        TransactionCache().save(
            ETH.chain_id, ADDR, [_tx_send(nonce=n) for n in (7, 6, 5)])
        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        plugin.widget().show()
        plugin.on_account_changed(ADDR)
        panel = plugin.widget()
        assert panel.table.rowCount() == 3
        key = (ETH.chain_id, ADDR.lower())
        plugin._on_failed(key, "HTTP Error 429: Too Many Requests")
        assert panel.table.rowCount() == 3
        assert not panel.status_lbl.isHidden()
        assert "429" in panel.status_lbl.text()

    def test_failed_fetch_with_nothing_known_shows_error(self, qtbot, tmp_qeth):
        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        plugin.widget().show()
        plugin.on_account_changed(ADDR)
        plugin._on_failed((ETH.chain_id, ADDR.lower()), "boom")
        assert plugin.widget().status_lbl.text() == \
            "Couldn't load transactions: boom"

    def test_open_with_held_history_does_not_refetch_newest(
            self, qtbot, tmp_qeth):
        """Opening an account whose history we hold (not from nonce 0, so not
        'full') must not re-read the explorer's newest page — the nonce check
        decides that. Only an empty cache fetches on open."""
        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        key = (ETH.chain_id, ADDR.lower())
        plugin._cache[key] = [_tx_send(nonce=n)
                              for n in range(200, 200 - plugin.INITIAL_BATCH, -1)]
        calls: list = []
        plugin._fetch_page = lambda k, a, page, **kw: calls.append(kw)
        plugin._refresh(ADDR, force_fetch=True)
        assert calls == []

        plugin._cache.pop(key)                      # never loaded → fetch it
        plugin._rendered_for = None
        plugin._refresh(ADDR, force_fetch=True)
        assert calls == [{}]

    def test_short_partial_history_pages_older_past_pending_row(
            self, qtbot, tmp_qeth):
        """A short partial cache (too few rows to scroll) backfills OLDER from
        its oldest MINED block — a pending row's block 0 must not become the
        cursor, which would read as 'nothing older' and end the history."""
        from dataclasses import replace
        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        key = (ETH.chain_id, ADDR.lower())
        mined = [replace(_tx_send(nonce=n), block_number=1000 + n)
                 for n in (9, 8)]
        pending = replace(_tx_send(nonce=10), block_number=0, pending=True)
        plugin._cache[key] = [pending, *mined]
        calls: list = []
        plugin._fetch_page = lambda k, a, page, **kw: calls.append(kw)
        plugin._refresh(ADDR, force_fetch=True)
        assert calls == [{"walk_on_overlap": True, "before_block": 1008}]

    def test_nonce_refetch_backs_off_while_explorer_lags(self, qtbot, tmp_qeth):
        """The chain is ahead but the explorer hasn't indexed the tx yet: one
        fetch, then no re-fetch on every 30 s poll until the hold elapses; the
        hold clears once the history catches up."""
        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        key = (ETH.chain_id, ADDR.lower())
        plugin._cache[key] = [_tx_send(nonce=n) for n in (4, 3)]
        calls: list = []
        plugin._fetch_page = lambda k, a, page, **kw: calls.append(1)
        plugin._on_external_nonce(key, 6)
        plugin._on_external_nonce(key, 6)          # next poll: still held
        assert calls == [1]
        strikes, _ = plugin._nonce_hold[key]
        plugin._nonce_hold[key] = (strikes, 0.0)   # hold elapsed
        plugin._on_external_nonce(key, 6)
        assert calls == [1, 1]
        plugin._cache[key] = [_tx_send(nonce=n) for n in (5, 4, 3)]
        plugin._on_external_nonce(key, 6)          # caught up
        assert key not in plugin._nonce_hold and calls == [1, 1]

    def test_failed_fetch_holds_further_fetches(self, qtbot, tmp_qeth):
        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        key = (ETH.chain_id, ADDR.lower())
        plugin._on_failed(key, "HTTP Error 429: Too Many Requests")
        host.started_workers.clear()
        plugin._fetch_page(key, ADDR, page=1)
        assert host.started_workers == []          # backing off
        first_deadline = plugin._fetch_hold[key][1]
        plugin._fetch_hold[key] = (1, 0.0)         # elapsed
        plugin._fetch_page(key, ADDR, page=1)
        assert len(host.started_workers) == 1
        plugin._on_failed(key, "HTTP Error 429: Too Many Requests")
        assert plugin._fetch_hold[key][0] == 2     # doubled
        assert plugin._fetch_hold[key][1] > first_deadline
        plugin._on_page_fetched(ETH.chain_id, key[1], 1, [], False)
        assert key not in plugin._fetch_hold       # success clears it

    def test_dropped_row_nonce_is_not_known(self, qtbot, tmp_qeth):
        """Our pending tx at nonce 5 was dropped — nonce 5 went to a tx sent
        elsewhere that we don't hold, so the chain's count 6 is news."""
        from dataclasses import replace
        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        key = (ETH.chain_id, ADDR.lower())
        plugin._cache[key] = [
            replace(_tx_send(nonce=5), block_number=0, dropped=True),
            *[_tx_send(nonce=n) for n in range(4, -1, -1)]]
        calls: list = []
        plugin._fetch_page = lambda k, a, page, **kw: calls.append(1)
        plugin._on_external_nonce(key, 6)
        assert calls == [1]

    def test_nonce_check_reads_disk_history_before_first_render(
            self, qtbot, tmp_qeth):
        """The 30 s poll can land before the tab ever rendered this account:
        compare against the saved history, not an empty memory cache (which
        made every poll look like news and hit the explorer)."""
        from qeth.transactions_cache import TransactionCache
        TransactionCache().save(
            ETH.chain_id, ADDR, [_tx_send(nonce=n) for n in (9, 8)])
        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        calls: list = []
        plugin._fetch_page = lambda k, a, page, **kw: calls.append(1)
        plugin._on_external_nonce((ETH.chain_id, ADDR.lower()), 10)
        assert calls == []

    def test_render_decoded_lays_out_python_signature(self, qtbot, tmp_qeth):
        """Decoded calls render with type annotations and the function
        name bold — the Python-flavoured ``name: type = value`` form."""
        from PySide6.QtGui import QFont
        from PySide6.QtWidgets import QTextEdit
        from qeth.plugins.transactions import _render_decoded

        edit = QTextEdit()
        qtbot.addWidget(edit)
        _render_decoded(edit, {
            "function": "transfer",
            "args": [
                {"name": "_to", "type": "address",
                 "value": "0x5d6a4ba137d77df7c3cdd7131c430da5497c7ace"},
                {"name": "_value", "type": "uint256", "value": "500000000"},
            ],
        })
        text = edit.toPlainText()
        # The whole signature is present, in declaration order, with
        # type annotations between name and value.
        assert "transfer(" in text
        assert "_to: address = 0x5d6a4ba137d77df7c3cdd7131c430da5497c7ace" in text
        assert "_value: uint256 = 500000000" in text
        assert text.index("_to") < text.index("_value")

        # Walk the document and confirm the function name's run is
        # bold while the surrounding text isn't. Qt picks an
        # actually-bold-capable family via QFontDatabase, so this
        # checks the live rendered font weight rather than just an
        # HTML attribute the engine might silently drop.
        doc = edit.document()
        block = doc.firstBlock()
        weights_by_text: dict[str, int] = {}
        it = block.begin()
        while not it.atEnd():
            frag = it.fragment()
            if frag.isValid():
                weights_by_text[frag.text()] = frag.charFormat().fontWeight()
            it += 1
        # The "transfer" fragment is bold; the "(" fragment around
        # it is rendered at normal weight.
        assert weights_by_text.get("transfer", QFont.Normal) >= QFont.Bold
        assert weights_by_text.get("(", QFont.Bold) < QFont.Bold

    def test_render_decoded_shows_additional_calldata(self, qtbot, tmp_qeth):
        """A gas-packed call (empty ABI, fat packed body) renders the leftover
        calldata as an 'additional calldata' section, not a bare 'swapCompact()'
        that hides the 251 real bytes."""
        from PySide6.QtWidgets import QTextEdit
        from qeth.plugins.transactions import _render_decoded

        edit = QTextEdit()
        qtbot.addWidget(edit)
        _render_decoded(edit, {
            "function": "swapCompact", "args": [],
            "extra": "0x" + "ab" * 200,
        })
        text = edit.toPlainText()
        assert "swapCompact(" in text
        assert "additional calldata" in text.lower()
        assert "200 bytes" in text
        assert "0x" + "ab" * 200 in text

    def test_render_decoded_no_extra_section_when_absent(self, qtbot, tmp_qeth):
        from PySide6.QtWidgets import QTextEdit
        from qeth.plugins.transactions import _render_decoded

        edit = QTextEdit()
        qtbot.addWidget(edit)
        _render_decoded(edit, {"function": "transfer", "args": []})
        assert "additional calldata" not in edit.toPlainText().lower()

    def test_render_decoded_highlights_own_addresses(self, qtbot, tmp_qeth):
        """An address argument that's one of the user's own wallets
        renders bold + italic; a stranger address does not."""
        from PySide6.QtGui import QFont
        from PySide6.QtWidgets import QTextEdit
        from qeth.plugins.transactions import _render_decoded

        mine = "0x7a16ff8270133f063aab6c9977183d9e72835428"
        other = "0x000000000000000000000000000000000000dead"
        edit = QTextEdit()
        qtbot.addWidget(edit)
        _render_decoded(edit, {
            "function": "transferFrom",
            "args": [
                {"name": "_from", "type": "address", "value": mine},
                {"name": "_to", "type": "address", "value": other},
            ],
        }, None, known_addresses={mine})

        # Collect every text run with bold+italic — the args land in
        # blocks after the first, so walk the whole document.
        bold_italic_runs: list[str] = []
        block = edit.document().firstBlock()
        while block.isValid():
            it = block.begin()
            while not it.atEnd():
                frag = it.fragment()
                if frag.isValid():
                    cf = frag.charFormat()
                    if cf.fontWeight() >= QFont.Bold and cf.fontItalic():
                        bold_italic_runs.append(frag.text())
                it += 1
            block = block.next()
        # Our address is bold+italic; the stranger isn't.
        assert any(mine in r for r in bold_italic_runs)
        assert not any("dead" in r.lower() for r in bold_italic_runs)

    def test_render_decoded_names_own_wallets_in_a_comment(self, qtbot, tmp_qeth):
        """The bold+italic says "one of yours" but not WHICH — a raw hex
        address is unrecognisable. When the caller passes the labelled book
        (Host.account_book) the wallet's label rides along as a `# ` comment,
        like the ERC-20 amount annotation. An unlabelled wallet has nothing to
        say, so it keeps the emphasis alone rather than an empty comment."""
        from PySide6.QtWidgets import QTextEdit
        from qeth.plugins.transactions import _render_decoded

        cold = "0x7a16ff8270133f063aab6c9977183d9e72835428"
        bare = "0x1111111111111111111111111111111111111111"
        other = "0x000000000000000000000000000000000000dead"
        edit = QTextEdit()
        qtbot.addWidget(edit)
        _render_decoded(edit, {
            "function": "transferFrom",
            "args": [
                {"name": "_from", "type": "address", "value": cold},
                {"name": "_mid", "type": "address", "value": bare},
                {"name": "_to", "type": "address", "value": other},
            ],
        }, None, known_addresses=[(cold.upper(), "Cold storage"), (bare, "")])

        lines = edit.toPlainText().splitlines()
        labelled = next(ln for ln in lines if cold in ln)
        assert labelled.rstrip().endswith("# Cold storage")
        # Case-insensitive match on the book side (it's stored checksummed).
        assert next(ln for ln in lines if bare in ln).rstrip().endswith(bare + ",")
        assert "#" not in next(ln for ln in lines if other in ln)

    def test_render_decoded_label_does_not_displace_the_amount_comment(
        self, qtbot, tmp_qeth,
    ):
        """The two `#` annotations share one slot but never collide — an
        address is never an amount. A token transfer to our own wallet shows
        both, one per line."""
        from PySide6.QtWidgets import QTextEdit
        from qeth.plugins.transactions import _render_decoded

        mine = "0x7a16ff8270133f063aab6c9977183d9e72835428"
        edit = QTextEdit()
        qtbot.addWidget(edit)
        _render_decoded(edit, {
            "function": "transfer",
            "args": [
                {"name": "_to", "type": "address", "value": mine},
                {"name": "_value", "type": "uint256", "value": "5000000"},
            ],
        }, {"symbol": "USDC", "decimals": 6},
            known_addresses=[(mine, "Savings")])

        text = edit.toPlainText()
        assert "# Savings" in text
        assert "# 5 USDC" in text

    def test_own_address_labels_is_idempotent(self):
        """Load-bearing: the dialogs normalise once into _known_addresses and
        hand THAT map to _render_decoded, which normalises again. A second pass
        that iterated the mapping would see bare address keys and re-label every
        one of them "" — the labels silently vanished from every dialog while
        the direct-call unit tests (which normalise once) stayed green."""
        from qeth.plugins.transactions import _own_address_labels

        once = _own_address_labels([("0xAbC", "Cold storage"), "0xDeF"])
        assert once == {"0xabc": "Cold storage", "0xdef": ""}
        assert _own_address_labels(once) == once
        assert _own_address_labels(None) == {}

    def test_render_decoded_expands_a_batched_call(self, qtbot, tmp_qeth):
        """A multicall renders as the calls it performs, indented under the
        array, instead of a wall of hex."""
        from PySide6.QtWidgets import QTextEdit
        from qeth.plugins.transactions import _render_decoded

        def _inner(fn, to):
            return {"name": "", "type": "bytes", "value": "0x" + "ab" * 40,
                    "call": {"function": fn, "args": [
                        {"name": "to", "type": "address", "value": to}]}}

        edit = QTextEdit()
        qtbot.addWidget(edit)
        _render_decoded(edit, {
            "function": "multicall",
            "args": [{"name": "data", "type": "bytes[]", "children": [
                _inner("transfer", "0x" + "11" * 20),
                _inner("claim", "0x" + "22" * 20),
            ]}],
        })
        lines = [ln.rstrip() for ln in edit.toPlainText().splitlines()]
        assert lines[0] == "multicall("
        assert "        transfer(" in lines
        assert "        claim(" in lines
        # the wrapper's raw hex is replaced by the call, not printed alongside
        assert not any("abab" in ln for ln in lines)

    def test_render_decoded_elides_a_long_bytes_blob(self, qtbot, tmp_qeth):
        """A 7 KB Merkle proof would bury the calls around it. Both ends plus
        the size stay visible, so the shape and length are still checkable."""
        from PySide6.QtWidgets import QTextEdit
        from qeth.plugins.transactions import _render_decoded

        blob = "0x" + "cd" * 3000
        edit = QTextEdit()
        qtbot.addWidget(edit)
        _render_decoded(edit, {"function": "setAccountData", "args": [
            {"name": "proof", "type": "bytes", "value": blob},
            {"name": "short", "type": "bytes", "value": "0x" + "ef" * 8},
        ]})
        text = edit.toPlainText()
        assert "# 3000 bytes" in text
        assert "…" in text and blob not in text          # elided
        assert "0x" + "ef" * 8 in text                    # short one intact

    ERC20_ABI_MIN = [{
        "type": "function", "name": "transfer", "stateMutability": "nonpayable",
        "inputs": [{"name": "to", "type": "address"},
                   {"name": "value", "type": "uint256"}],
        "outputs": [{"name": "", "type": "bool"}]}]

    def _batch_tree(self, *entries):
        return {"function": "execTransaction",
                "args": [{"name": "data", "type": "bytes",
                          "value": "0x8d80ff0a", "batch": list(entries)}]}

    def test_batch_entries_decode_against_their_own_target(self, tmp_qeth):
        """A Safe batch calls several DIFFERENT contracts, so each entry is
        decoded with its own target's ABI — not the Safe's."""
        from types import SimpleNamespace
        from qeth.plugins.transactions import enrich_batch_entries
        usdc = "0x" + "a0" * 20
        tree = self._batch_tree({
            "operation": 0, "to": usdc, "value": 0,
            "data": "0xa9059cbb" + "00" * 12 + "11" * 20 + f"{42:064x}"})
        pending = enrich_batch_entries(
            tree, 1, abi_for=lambda a: self.ERC20_ABI_MIN if a == usdc else None,
            token_info=lambda cid, a: SimpleNamespace(symbol="USDC"))
        entry = tree["args"][0]["batch"][0]
        assert pending == set()
        assert entry["call"]["function"] == "transfer"
        assert entry["call"]["args"][1]["value"] == "42"
        assert entry["symbol"] == "USDC"

    def test_unresolved_target_is_reported_not_guessed(self, tmp_qeth):
        """No ABI for the target → the address is returned as pending (so the
        caller fetches it) and the entry stays undecoded. Deliberately NOT
        filled from the 4-byte database: its entries collide, and 0xa9059cbb
        resolves there to the crafted `workMyDirefulOwner(uint256,uint256)` as
        readily as to `transfer` — a confident lie in the signing dialog."""
        from qeth.plugins.transactions import enrich_batch_entries
        other = "0x" + "bb" * 20
        tree = self._batch_tree({
            "operation": 0, "to": other, "value": 0,
            "data": "0xa9059cbb" + "00" * 12 + "11" * 20 + f"{42:064x}"})
        pending = enrich_batch_entries(tree, 1, abi_for=lambda a: None)
        assert pending == {other}
        assert "call" not in tree["args"][0]["batch"][0]

    def test_paired_payload_decodes_against_its_target(self, qtbot, tmp_qeth):
        """A Safe forwarding ONE call: the `data` argument is decoded with the
        ABI of the `to` it names, and renders as that target's call instead of
        raw hex. This is the common Safe tx — batches are the rarer case."""
        from types import SimpleNamespace
        from PySide6.QtWidgets import QTextEdit
        from qeth.plugins.transactions import _render_decoded, enrich_batch_entries
        target = "0x" + "77" * 20
        tree = {"function": "execTransaction", "args": [
            {"name": "to", "type": "address", "value": target},
            {"name": "data", "type": "bytes", "target": target,
             "value": "0xa9059cbb" + "00" * 12 + "11" * 20 + f"{42:064x}"},
        ]}
        pending = enrich_batch_entries(
            tree, 1, abi_for=lambda a: self.ERC20_ABI_MIN,
            token_info=lambda cid, a: SimpleNamespace(symbol="USDC"))
        assert pending == set()
        edit = QTextEdit()
        qtbot.addWidget(edit)
        _render_decoded(edit, tree)
        text = edit.toPlainText()
        assert f"data: bytes = USDC {target}.transfer(" in text
        assert "value: uint256 = 42" in text
        assert "0xa9059cbb" not in text        # replaced, not printed alongside

    def test_deeply_nested_batch_entries_are_resolved(self, tmp_qeth):
        """multiSend → execTransaction → multiSend is a real Safe shape. The
        walker must descend into an entry's own decoded call, or the innermost
        entries never reach the resolver and render as 'unverified' despite
        having an ABI available."""
        from qeth.plugins.transactions import enrich_batch_entries
        inner_target = "0x" + "99" * 20
        tree = self._batch_tree({
            "operation": 0, "to": "0x" + "55" * 20, "value": 0, "data": "0x",
            "call": {"function": "execTransaction", "args": [
                {"name": "data", "type": "bytes", "value": "0x8d80ff0a",
                 "batch": [{"operation": 0, "to": inner_target, "value": 0,
                            "data": "0xa9059cbb" + "00" * 12 + "11" * 20
                                    + f"{7:064x}"}]}]}})
        pending = enrich_batch_entries(
            tree, 1, abi_for=lambda a: self.ERC20_ABI_MIN if a == inner_target
            else None)
        deep = (tree["args"][0]["batch"][0]["call"]["args"][0]["batch"][0])
        assert pending == set()
        assert deep["call"]["function"] == "transfer"

    def test_render_batch_names_target_and_flags_delegatecall(self, qtbot,
                                                              tmp_qeth):
        from PySide6.QtWidgets import QTextEdit
        from qeth.plugins.transactions import _render_decoded
        usdc, lib, unknown = "0x" + "a0" * 20, "0x" + "cc" * 20, "0x" + "bb" * 20
        tree = self._batch_tree(
            {"operation": 0, "to": usdc, "value": 0, "symbol": "USDC",
             "data": "0x", "call": {"function": "transfer", "args": [
                 {"name": "value", "type": "uint256", "value": "42"}]}},
            {"operation": 1, "to": lib, "value": 0, "data": "0x",
             "call": {"function": "setup", "args": []}},
            {"operation": 0, "to": unknown, "value": 0,
             "data": "0xa9059cbb" + "00" * 32},
        )
        edit = QTextEdit()
        qtbot.addWidget(edit)
        _render_decoded(edit, tree)
        text = edit.toPlainText()
        assert "multiSend(  # 3 calls" in text
        assert f"USDC {usdc}.transfer(" in text        # symbol + target + fn
        assert "⚠ delegatecall" in text                 # operation == 1 flagged
        # the entry we couldn't resolve shows its selector, not a guessed name
        assert f"{unknown}.0xa9059cbb…" in text
        assert "unverified contract — selector only" in text
        assert "transfer(address,uint256)" not in text

    def _batch_details_dialog(self, source, started):
        """A details dialog whose ABI source is ``source``; only the per-target
        ABI fetches are started (collected in ``started``), so nothing else in
        the dialog reaches the network."""
        from unittest.mock import MagicMock
        from qeth.plugins.transactions import (
            AbiFetchWorker, TransactionDetailsDialog)

        def start_worker(worker):
            if isinstance(worker, AbiFetchWorker):
                started.append(worker)
                worker.start()

        tx = Transaction(
            chain_id=1, hash="0x" + "cc" * 32, block_number=1,
            timestamp=1779618611, nonce=1, from_addr=ADDR,
            to_addr="0x" + "22" * 20, value_wei=0, gas_used=21000,
            gas_price_wei=10**9, method_id="", input_data="0x", success=True,
        )
        cache = MagicMock()
        cache.load.return_value = None          # nothing cached, ever
        return TransactionDetailsDialog(
            tx, ETH, abi_source=source, abi_cache=cache,
            start_worker=start_worker, token_info=lambda *a: None,
            icon_cache=MagicMock(), native_price_usd=None,
        )

    def test_failed_batch_target_fetch_is_not_retried_in_a_loop(
            self, qtbot, tmp_qeth):
        """A target whose ABI fetch fails (an explorer 429) caches nothing, so
        each re-render reports it pending again. Re-requesting it there was an
        endless fetch loop — a 429 storm that kept going after the dialog
        closed. One request per target per dialog; the entry keeps its
        selector."""
        target = "0x" + "8f" * 20
        fetches: list[str] = []

        class Failing:
            def fetch(self, chain_id, address):
                fetches.append(address)
                raise RuntimeError("HTTP Error 429: Too Many Requests")

        started: list = []
        dlg = self._batch_details_dialog(Failing(), started)
        qtbot.addWidget(dlg)
        dlg._render_decoded_call(self._batch_tree({
            "operation": 0, "to": target, "value": 0,
            "data": "0xa9059cbb" + "00" * 64}))
        qtbot.waitUntil(lambda: bool(fetches))
        qtbot.wait(300)               # time for a looping re-render to refetch
        for worker in started:
            assert worker.wait(2000)
        assert fetches == [target]
        assert f"{target}.0xa9059cbb…" in dlg.decoded_view.toPlainText()

    def test_batch_fetch_landing_after_close_is_ignored(self, qtbot, tmp_qeth):
        """The dialog frees itself on close while a target's fetch may still
        be in flight; its late result must not reach the freed text view (it
        raised 'Internal C++ object already deleted') or start another fetch."""
        target = "0x" + "8f" * 20
        fetches: list[str] = []
        release = threading.Event()

        class Slow:
            def fetch(self, chain_id, address):
                fetches.append(address)
                release.wait(5)
                raise RuntimeError("HTTP Error 429: Too Many Requests")

        started: list = []
        dlg = self._batch_details_dialog(Slow(), started)
        destroyed: list[bool] = []
        dlg.destroyed.connect(lambda *_: destroyed.append(True))
        dlg.show()
        dlg._render_decoded_call(self._batch_tree({
            "operation": 0, "to": target, "value": 0,
            "data": "0xa9059cbb" + "00" * 64}))
        qtbot.waitUntil(lambda: bool(fetches))
        dlg.reject()                       # dismiss → finished → deleteLater
        qtbot.waitUntil(lambda: bool(destroyed), timeout=2000)
        release.set()
        for worker in started:
            assert worker.wait(2000)
        qtbot.wait(100)                    # deliver the late ready
        assert fetches == [target]

    def test_pick_mono_font_returns_family_with_bold_variant(self, qtbot):
        """The function name in the decoded-call view stays bold only
        if the chosen monospace family ships a Bold style. The CSS
        ``monospace`` alias on some Linux systems resolves to a
        Regular-only family — must pick a richer one."""
        from PySide6.QtGui import QFontDatabase
        from qeth.plugins.transactions import _pick_mono_font

        font = _pick_mono_font()
        family = font.family()
        styles = QFontDatabase.styles(family)
        # If this fails the test machine literally has no monospace
        # family with bold installed — accept the fallback. But on
        # any normal dev box at least one of DejaVu / Liberation /
        # Noto / etc. should be present.
        if family != "monospace":
            assert any("bold" in s.lower() for s in styles), (
                f"picked font {family!r} has no Bold style: {styles}"
            )

    def test_render_decoded_uses_fixed_pitch_font(self, qtbot, tmp_qeth):
        """Regression: QFontDatabase.systemFont(FixedFont) returned
        ``Ubuntu`` (not actually fixed-pitch) on the developer's
        system, so columns didn't align. The renderer must pick a
        font whose resolved info reports fixedPitch=True."""
        from PySide6.QtGui import QFontInfo
        from PySide6.QtWidgets import QTextEdit
        from qeth.plugins.transactions import _render_decoded

        edit = QTextEdit()
        qtbot.addWidget(edit)
        _render_decoded(edit, {
            "function": "transfer",
            "args": [{"name": "_to", "type": "address", "value": "0x…"}],
        })
        # Walk the first fragment and confirm its font resolves to
        # something Qt's QFontInfo says is fixed-pitch.
        doc = edit.document()
        block = doc.firstBlock()
        it = block.begin()
        frag = it.fragment()
        assert frag.isValid()
        info = QFontInfo(frag.charFormat().font())
        assert info.fixedPitch(), (
            f"Decoded-call font {info.family()!r} is not fixed-pitch — "
            "columns will misalign in the dialog"
        )

    def test_render_decoded_nests_struct_with_indent(self, qtbot, tmp_qeth):
        """Tuple args expand into an indented Python-dict-style
        block: child fields one level deeper, each with its own type
        annotation, closing brace at the parent's indent level."""
        from PySide6.QtWidgets import QTextEdit
        from qeth.plugins.transactions import _render_decoded

        edit = QTextEdit()
        qtbot.addWidget(edit)
        _render_decoded(edit, {
            "function": "register",
            "args": [{
                "name": "data", "type": "tuple", "children": [
                    # Renderer just emits the values verbatim — the
                    # _stringify step is what adds quotes around
                    # string types. We pass the already-quoted form.
                    {"name": "label", "type": "string", "value": '"qeth"'},
                    {"name": "secret", "type": "bytes32",
                     "value": "0x99" + "ff" * 31},
                ],
            }],
        })
        text = edit.toPlainText()
        lines = text.splitlines()
        # Layout: function(\n   …last child without trailing comma\n   …\n)
        assert lines[0] == "register("
        assert lines[1] == "    data: tuple = {"
        # First child has a comma; last child does not. The closing
        # brace also has no trailing comma because data is the last
        # (and only) top-level arg.
        assert lines[2] == '        label: string = "qeth",'
        assert lines[3].startswith("        secret: bytes32 = 0x99")
        assert not lines[3].endswith(",")
        assert lines[4] == "    }"
        assert lines[5] == ")"

    def test_double_click_opens_details_dialog(self, qtbot, tmp_qeth):
        """Double-clicking a row should open TransactionDetailsDialog
        with the right tx and chain wired through. Plugin no-ops the
        ABI fetch worker so the test doesn't hit Blockscout."""
        from qeth.plugins.transactions import (
            TransactionDetailsDialog,
        )
        from qeth.transactions_cache import TransactionCache

        sample_tx = Transaction(
            chain_id=1, hash="0x" + "aa" * 32, block_number=100,
            timestamp=1779618611, nonce=42, from_addr=ADDR,
            to_addr="0xdac17f958d2ee523a2206206994597c13d831ec7",
            value_wei=0, gas_used=63197, gas_price_wei=10**9,
            method_id="0xa9059cbb",
            input_data=(
                "0xa9059cbb"
                "0000000000000000000000005d6a4ba137d77df7c3cdd7131c430da5497c7ace"
                "000000000000000000000000000000000000000000000000000000001dcd6500"
            ),
            success=True,
        )
        TransactionCache().save(ETH.chain_id, ADDR, [sample_tx])

        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        plugin.on_activated()

        # Capture the dialog the plugin opens.
        opened: list[TransactionDetailsDialog] = []
        orig_show = TransactionDetailsDialog.show

        def _capture(self):
            opened.append(self)
            # Don't actually call show() — keeps the test offscreen.

        try:
            TransactionDetailsDialog.show = _capture
            # Emulate double-click → plugin._show_tx_details.
            plugin._panel.tx_details_requested.emit(sample_tx)
        finally:
            TransactionDetailsDialog.show = orig_show

        assert len(opened) == 1
        dialog = opened[0]
        assert dialog.tx is sample_tx
        assert dialog.chain is ETH

    @pytest.mark.parametrize("cached, payload, expected", [
        (True, None, "Used"),
        (False, None, "None"),
        (None, {"type": "0x2", "accessList": [{"address": ADDR, "storageKeys": []}]}, "Used"),
        (None, {"type": "0x2", "accessList": []}, "None"),
        (None, {"type": "0x2"}, "Could not verify"),
        (None, None, "Could not verify"),
    ])
    def test_details_show_signed_access_list_status(self, qtbot, monkeypatch, cached, payload, expected):
        from unittest.mock import MagicMock
        from qeth.plugins.transactions import AccessListStatusWorker, EthClient, TransactionDetailsDialog

        tx = Transaction(
            chain_id=1, hash="0x" + "aa" * 32, block_number=1,
            timestamp=1779618611, nonce=1, from_addr=ADDR,
            to_addr="0x" + "22" * 20, value_wei=0, gas_used=21000,
            gas_price_wei=10**9, method_id="", input_data="0x", success=True,
            access_list_used=cached,
        )
        rpc = MagicMock(return_value=payload)
        monkeypatch.setattr(EthClient, "rpc", rpc)

        def start(worker):
            if isinstance(worker, AccessListStatusWorker):
                worker.run()

        dlg = TransactionDetailsDialog(
            tx, ETH, abi_source=None, abi_cache=MagicMock(), start_worker=start)
        qtbot.addWidget(dlg)
        assert dlg._access_list_value.text() == expected
        if cached is None:
            rpc.assert_called_once_with("eth_getTransactionByHash", [tx.hash])
        else:
            rpc.assert_not_called()

    def test_details_dialog_closes_on_escape(self, qtbot, tmp_qeth):
        """Esc must dismiss the (modeless) details dialog — its Close
        button has no mnemonic, so Escape is the keyboard exit."""
        from unittest.mock import MagicMock
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from qeth.plugins.transactions import TransactionDetailsDialog

        tx = Transaction(
            chain_id=1, hash="0x" + "aa" * 32, block_number=1,
            timestamp=1779618611, nonce=1, from_addr=ADDR,
            to_addr="0x" + "22" * 20, value_wei=0, gas_used=21000,
            gas_price_wei=10**9, method_id="", input_data="0x", success=True,
        )
        dlg = TransactionDetailsDialog(
            tx, ETH, abi_source=MagicMock(), abi_cache=MagicMock(),
            start_worker=lambda w: None, token_info=lambda *a: None,
            icon_cache=MagicMock(), native_price_usd=None,
        )
        qtbot.addWidget(dlg)
        dlg.show()
        assert dlg.isVisible()
        QTest.keyClick(dlg, Qt.Key_Escape)
        assert not dlg.isVisible()

    def test_details_dialog_freed_on_dismiss(self, qtbot, tmp_qeth):
        """5f: the dialog frees itself on dismissal instead of living — and
        receiving IconCache.icon_ready — until the app closes."""
        from unittest.mock import MagicMock
        from qeth.plugins.transactions import TransactionDetailsDialog

        tx = Transaction(
            chain_id=1, hash="0x" + "bb" * 32, block_number=1,
            timestamp=1779618611, nonce=1, from_addr=ADDR,
            to_addr="0x" + "22" * 20, value_wei=0, gas_used=21000,
            gas_price_wei=10**9, method_id="", input_data="0x", success=True,
        )
        dlg = TransactionDetailsDialog(
            tx, ETH, abi_source=MagicMock(), abi_cache=MagicMock(),
            start_worker=lambda w: None, token_info=lambda *a: None,
            icon_cache=MagicMock(), native_price_usd=None,
        )
        destroyed = []
        dlg.destroyed.connect(lambda *_: destroyed.append(True))
        dlg.show()
        dlg.reject()                       # dismiss → finished → deleteLater
        qtbot.waitUntil(lambda: bool(destroyed), timeout=2000)
        assert destroyed                   # the C++ object was actually freed

    def test_tab_reactivation_preserves_table(self, qtbot, tmp_qeth):
        """Switching away to the Tokens tab and back must NOT throw
        away anything on screen. The plugin sees on_activated for the
        same (chain, addr) it already painted and leaves the panel
        untouched — Qt then preserves both contents and the scrollbar
        position, just like tabs in a browser."""
        from qeth.transactions_cache import TransactionCache
        cache = [
            Transaction(
                chain_id=1, hash="0x" + format(i, "064x"),
                block_number=i, timestamp=i, nonce=i,
                from_addr=ADDR, to_addr="0xfeed",
                value_wei=0, gas_used=0, gas_price_wei=0,
                method_id="", input_data="0x", success=True,
            )
            for i in range(300, 0, -1)
        ]
        TransactionCache().save(ETH.chain_id, ADDR, cache)

        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())

        # First activation paints up to INITIAL_VISIBLE rows.
        plugin.on_activated()
        first_count = plugin.widget().table.rowCount()
        assert first_count == min(plugin.INITIAL_VISIBLE, 300)

        # Tab switch away then back — second on_activated for the
        # same view must NOT touch the table.
        plugin.on_activated()
        assert plugin.widget().table.rowCount() == first_count

    def test_scroll_loads_older_via_block_cursor(self, qtbot, tmp_qeth,
                                                 monkeypatch):
        """Older history loads on scroll via the endblock cursor (page
        stays 1, no page × offset cap). The cursor walks down from the
        oldest loaded block until it reaches the start of history."""
        from qeth.plugins.transactions import (
            NonceCheckWorker, ReceiptScanWorker, TxActivityWorker)
        from qeth.transactions_cache import TransactionCache

        # The _start wrapper below runs EVERY spawned worker inline — and the
        # refresh path kicks network followers beyond the paging under test:
        # an immediate external-nonce check plus per-page activity/receipt
        # scans, each a real RPC/explorer roundtrip on the main thread.
        for cls in (NonceCheckWorker, TxActivityWorker, ReceiptScanWorker):
            monkeypatch.setattr(cls, "run", lambda self: None)

        def _mk(n: int) -> Transaction:
            return Transaction(
                chain_id=1, hash="0x" + format(n, "064x"),
                block_number=n, timestamp=n, nonce=n,
                from_addr=ADDR, to_addr="0xfeed",
                value_wei=0, gas_used=0, gas_price_wei=0,
                method_id="", input_data="0x", success=True,
            )

        # Cache holds the newest 100 (blocks/nonces 199..100); the older
        # half (99..0) is only on the wire, reachable via the cursor.
        TransactionCache().save(
            ETH.chain_id, ADDR, [_mk(n) for n in range(199, 99, -1)])

        class _Source:
            def __init__(self):
                self.cursors: list = []

            def supports(self, _c):
                return True

            def list_transactions(self, _c, _a, page=1, limit=50,
                                  before_block=None):
                self.cursors.append(before_block)
                top = 199 if before_block is None else before_block
                return [_mk(n) for n in range(top, max(-1, top - limit), -1)
                        if n >= 0]

        source = _Source()
        plugin = TransactionsPlugin(source=source)
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        original_start = host.start_worker

        def _start(worker):
            original_start(worker)
            worker.run()

        host.start_worker = _start

        plugin.on_activated()
        key = (ETH.chain_id, ADDR.lower())
        # Reveal cached rows, then scroll → block-cursor fetches older,
        # walking endblock down until the start of history (nonce 0).
        for _ in range(60):
            if min(t.nonce for t in plugin._cache[key]) == 0:
                break
            plugin._on_scroll_bottom()
        assert min(t.nonce for t in plugin._cache[key]) == 0
        # Opening a held history never re-reads the newest page (only the
        # nonce check does, when the chain is ahead) — every fetch is older.
        assert source.cursors and None not in source.cursors
        assert source.cursors[0] == 100                    # oldest cached block

    def test_scroll_bottom_walks_block_cursor(self, qtbot, tmp_qeth):
        """The scrolled_to_bottom signal drives load-on-scroll: once the
        cache is shown, each emission kicks one worker that pages OLDER
        via the block cursor (page stays 1; endblock = oldest loaded
        block) — no page × offset ≤ 10000 cap."""
        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())

        # Seed page 1 with INITIAL_BATCH-many sent rows so the
        # auto-walk-to-fill-batch doesn't fire from the seed
        # itself — we want this test to exercise the scroll
        # mechanic, not the fill-on-thin-yield walker.
        seed = [Transaction(
            chain_id=1, hash="0x" + format(n, "064x"), block_number=n,
            timestamp=n, nonce=n, from_addr=ADDR, to_addr="0xbeef",
            value_wei=0, gas_used=0, gas_price_wei=0,
            method_id="", input_data="0x", success=True,
        ) for n in range(plugin.INITIAL_BATCH, 0, -1)]
        plugin._on_page_fetched(ETH.chain_id, ADDR.lower(), 1, seed, True)
        host.started_workers.clear()

        plugin._on_scroll_bottom()
        assert len(host.started_workers) == 1
        assert host.started_workers[0].page == 1
        # endblock = oldest loaded block (the seed's lowest block is 1).
        assert host.started_workers[0].before_block == 1

        # Once we record an exhausted history, further scrolls no-op.
        plugin._exhausted.add((ETH.chain_id, ADDR.lower()))
        host.started_workers.clear()
        plugin._on_scroll_bottom()
        assert host.started_workers == []

    def test_refresh_backfills_a_partial_cache_stub(self, qtbot, tmp_qeth):
        """An interrupted earlier load can leave a < INITIAL_BATCH stub in
        cache. A refresh whose page 1 only re-confirms the stub (so it did NOT
        progress) must still walk older to backfill the view — not freeze at
        the stub (the _yb.eth "stuck at 7 of 657" bug)."""
        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        # A 7-row stub already persisted (blocks/nonces 100..106).
        stub = [Transaction(
            chain_id=1, hash="0x" + format(b, "064x"), block_number=b,
            timestamp=b, nonce=b, from_addr=ADDR, to_addr="0xbeef",
            value_wei=0, gas_used=0, gas_price_wei=0,
            method_id="", input_data="0x", success=True,
        ) for b in range(106, 99, -1)]
        plugin._cache[(ETH.chain_id, ADDR.lower())] = list(stub)
        host.started_workers.clear()
        # Refresh: page 1 returns the same stub (overlap -> did not progress).
        plugin._on_page_fetched(ETH.chain_id, ADDR.lower(), 1, list(stub), True)
        # Walks older from the oldest stub block to backfill, despite no progress.
        assert len(host.started_workers) == 1
        assert host.started_workers[0].before_block == 100

    def test_overlap_only_page_skips_the_disk_save(self, qtbot, tmp_qeth):
        """A page-1 refresh that merely re-confirms the cache must NOT
        re-serialize it — json.dumps of a busy wallet's multi-MB cache cost
        ~150 ms on the main thread on every tab open. A page that CHANGES an
        entry (pending→confirmed) must still save."""
        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        key = (ETH.chain_id, ADDR.lower())
        pend = Transaction(
            chain_id=1, hash="0x" + "cd" * 32, block_number=200,
            timestamp=200, nonce=7, from_addr=ADDR, to_addr="0xbeef",
            value_wei=0, gas_used=0, gas_price_wei=0,
            method_id="", input_data="0x", success=True, pending=True,
        )
        plugin._cache[key] = [pend]
        saves: list = []
        plugin._disk_cache.save = (          # type: ignore[method-assign]
            lambda *a, **k: saves.append(a))

        # Pure overlap: the page returns exactly what's cached -> no save.
        plugin._on_page_fetched(ETH.chain_id, ADDR.lower(), 1, [pend], True)
        assert saves == []

        # Same hash, changed fields (confirmed now) -> must save.
        from dataclasses import replace
        confirmed = replace(pend, pending=False, block_number=201)
        plugin._on_page_fetched(
            ETH.chain_id, ADDR.lower(), 1, [confirmed], True)
        assert len(saves) == 1

    def test_walk_advances_by_raw_block_past_received_only_window(self, qtbot, tmp_qeth):
        """Receive-heavy account: an older-walk page brings NO new sent tx
        (the window was all received), but its RAW oldest block reached older
        ground — so the walk keeps going, advancing by that raw block, instead
        of declaring exhaustion (the _yb.eth "stuck at 3 of 657" bug)."""
        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        key = (ETH.chain_id, ADDR.lower())
        stub = [Transaction(
            chain_id=1, hash="0x" + format(b, "064x"), block_number=b,
            timestamp=b, nonce=b, from_addr=ADDR, to_addr="0xbeef",
            value_wei=0, gas_used=0, gas_price_wei=0,
            method_id="", input_data="0x", success=True,
        ) for b in (300, 299, 298)]
        plugin._cache[key] = list(stub)
        host.started_workers.clear()
        # Walk page re-confirms only the boundary sent tx (block 298, overlap),
        # but the raw window reached down to block 250 (received txs stripped).
        plugin._on_page_fetched(ETH.chain_id, ADDR.lower(), 1, [stub[-1]], True,
                                walk_on_overlap=True, raw_oldest=250,
                                requested_before=298)
        assert key not in plugin._exhausted
        assert len(host.started_workers) == 1
        assert host.started_workers[0].before_block == 250   # advanced by raw

    def test_walk_stops_when_raw_cursor_truly_stalls(self, qtbot, tmp_qeth):
        """If the raw cursor can't advance (a single block heavier than a page)
        AND nothing new surfaced, the walk has genuinely bottomed out."""
        plugin = TransactionsPlugin()
        host = _StubHost(address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        key = (ETH.chain_id, ADDR.lower())
        stub = [Transaction(
            chain_id=1, hash="0x" + format(b, "064x"), block_number=b,
            timestamp=b, nonce=b, from_addr=ADDR, to_addr="0xbeef",
            value_wei=0, gas_used=0, gas_price_wei=0,
            method_id="", input_data="0x", success=True,
        ) for b in (300, 299, 298)]
        plugin._cache[key] = list(stub)
        host.started_workers.clear()
        plugin._on_page_fetched(ETH.chain_id, ADDR.lower(), 1, [stub[-1]], True,
                                walk_on_overlap=True, raw_oldest=298,
                                requested_before=298)   # cursor did not advance
        assert key in plugin._exhausted
        assert host.started_workers == []

    def test_worker_signals_has_more_only_on_full_page(self, qtbot, tmp_qeth):
        """Blockscout returns a partial last page; the worker uses
        ``len(raw) >= page_size`` to detect it and tells the caller
        not to ask for more — that's what stops the load-on-scroll
        cascade gracefully."""
        from qeth.plugins.transactions import TransactionsWorker

        def _mk(suffix):
            return Transaction(
                chain_id=1, hash="0x" + suffix * 32, block_number=1,
                timestamp=1, nonce=1, from_addr=ADDR, to_addr="0xfeed",
                value_wei=0, gas_used=0, gas_price_wei=0,
                method_id="", input_data="0x", success=True,
            )

        # Page returns 3 rows out of a 5-row limit — that's a partial
        # page, meaning no more data on the wire.
        class _Source:
            def supports(self, _c):
                return True

            def list_transactions(self, _c, _a, page=1, limit=50, before_block=None):
                return [_mk("aa"), _mk("bb"), _mk("cc")]

        captured = []
        worker = TransactionsWorker(
            _Source(), ETH, ADDR, page=1, page_size=5,
        )
        worker.fetched.connect(
            lambda _c, _a, _i, _txs, more: captured.append(more)
        )
        worker.run()
        assert captured == [False]

    def test_unsupported_chain_shows_error_when_activated(self, qtbot, tmp_qeth):
        from qeth.chains import Chain
        fake_chain = Chain(name="Fake", chain_id=999_999, rpc_url="https://x")
        plugin = TransactionsPlugin()
        host = _StubHost(chain=fake_chain, address=ADDR)
        plugin.attach(host)
        qtbot.addWidget(plugin.widget())
        # Pretend the panel is visible so on_activated takes the fetch path.
        plugin.widget().show()
        plugin.on_activated()
        # No host.start_worker should have been called — supports() returned
        # False, so we short-circuited with an error message.
        assert host.started_workers == []
        assert not plugin.widget().status_lbl.isHidden()
        assert "aren't available" in plugin.widget().status_lbl.text()


# --- TokensPlugin -----------------------------------------------------------

@pytest.fixture
def tokens_plugin(qtbot, tmp_qeth, monkeypatch):
    """A TokensPlugin with all background workers neutralized."""
    from qeth.plugins import tokens as tp

    def _noop_run(self):
        return

    for cls_name in (
        "TokenListsLoader", "TokenListWorker", "BalanceWorker",
        "PricesWorker", "RiskWorker", "MetadataWorker",
    ):
        cls = getattr(tp, cls_name)
        monkeypatch.setattr(cls, "run", _noop_run)

    from qeth.store import Store
    store = Store.load()
    plugin = TokensPlugin(store)
    qtbot.addWidget(plugin.widget())
    return plugin


class TestOnReceiptConfirmed:
    """Plugin slot driven by PendingTxWatcher: replace the pending
    entry in the cache with one built from the receipt, persist,
    and re-render the panel if it's currently showing the view."""

    def _pending(self, **overrides) -> Transaction:
        base = dict(
            chain_id=1, hash="0x" + "ab" * 32, block_number=0,
            timestamp=1700, nonce=5, from_addr=ADDR, to_addr="0xbeef",
            value_wei=0, gas_used=0, gas_price_wei=2 * 10**9,
            method_id="", input_data="0x", success=True, pending=True,
        )
        base.update(overrides)
        return Transaction(**base)

    def _confirmed_receipt(self):
        return {
            "blockNumber": "0x1234",
            "gasUsed": "0xc350",
            "status": "0x1",
            "effectiveGasPrice": "0x77359400",
        }

    def test_replaces_pending_entry_and_persists(self, qtbot, tmp_qeth):
        plugin = TransactionsPlugin()
        qtbot.addWidget(plugin.widget())
        key = (ETH.chain_id, ADDR.lower())
        plugin._cache[key] = [self._pending()]
        plugin._disk_cache.save(*key, plugin._cache[key])

        plugin._on_receipt_confirmed(ETH, plugin._cache[key][0].hash,
                                      self._confirmed_receipt())

        tx = plugin._cache[key][0]
        assert tx.pending is False
        assert tx.success is True
        assert tx.block_number == 0x1234
        # Disk round-trip too.
        disk = plugin._disk_cache.load(*key)
        assert disk[0].pending is False
        assert disk[0].block_number == 0x1234

    def test_bails_when_entry_already_confirmed(self, qtbot, tmp_qeth):
        """Race: Blockscout refresh got the confirmed entry into the
        cache before the receipt poll. ``merge_txs`` dedup overrode
        the pending entry; the slot must no-op rather than rewriting
        with potentially-staler data."""
        plugin = TransactionsPlugin()
        qtbot.addWidget(plugin.widget())
        key = (ETH.chain_id, ADDR.lower())
        confirmed = self._pending(block_number=999, pending=False)
        plugin._cache[key] = [confirmed]
        plugin._on_receipt_confirmed(ETH, confirmed.hash,
                                      self._confirmed_receipt())
        # Untouched — same object kept.
        assert plugin._cache[key][0] is confirmed
        assert plugin._cache[key][0].block_number == 999

    def test_no_match_in_cache_is_a_noop(self, qtbot, tmp_qeth):
        """Hash isn't in the cache (e.g. another app removed it).
        Shouldn't raise, shouldn't mutate."""
        plugin = TransactionsPlugin()
        qtbot.addWidget(plugin.widget())
        other = self._pending(hash="0x" + "cd" * 32)
        plugin._cache[(ETH.chain_id, ADDR.lower())] = [other]
        plugin._on_receipt_confirmed(ETH, "0x" + "ee" * 32,
                                      self._confirmed_receipt())
        # Still pending, still in cache.
        assert plugin._cache[(ETH.chain_id, ADDR.lower())][0].pending is True

    def test_rerenders_panel_when_view_is_active(self, qtbot, tmp_qeth):
        """If ``_rendered_for`` matches the cache key, the panel is
        re-rendered so the row's status glyph flips from ⏳ to ✓."""
        plugin = TransactionsPlugin()
        panel = plugin.widget()
        qtbot.addWidget(panel)
        key = (ETH.chain_id, ADDR.lower())
        plugin._cache[key] = [self._pending()]
        panel.set_context(ETH, ADDR)
        panel.show_transactions(plugin._cache[key])
        plugin._rendered_for = key
        assert panel.table.item(0, 0).toolTip() == "Pending"

        plugin._on_receipt_confirmed(ETH, plugin._cache[key][0].hash,
                                      self._confirmed_receipt())
        assert panel.table.item(0, 0).toolTip() == "Success"

    def test_duplicate_deliveries_run_side_effects_once(self, qtbot, tmp_qeth):
        """A confirmation is delivered repeatedly — the ws watcher re-probes a
        still-pending tx every block until the snapshot is rebuilt. The
        receipt side effects (the tx_confirmed fan-out and the tokens
        receipt-log credit, a non-idempotent delta) must fire ONCE, or a
        received token's balance transiently doubles. Regression for 1c."""
        plugin = TransactionsPlugin()
        qtbot.addWidget(plugin.widget())
        key = (ETH.chain_id, ADDR.lower())
        plugin._cache[key] = [self._pending()]
        h = plugin._cache[key][0].hash

        fired: list = []
        plugin.tx_confirmed.connect(lambda c, hh, r: fired.append(hh))
        credits: list = []
        plugin.host = type("H", (), {})()
        _tokens = type(
            "T", (), {"note_receipt_logs":
                      lambda self, c, r: credits.append(r)})()
        plugin.host.plugin = lambda pid: _tokens if pid == "tokens" else None

        for _ in range(5):   # five duplicate deliveries
            plugin._on_receipt_confirmed(ETH, h, self._confirmed_receipt())

        assert fired == [h]        # tx_confirmed emitted exactly once
        assert len(credits) == 1   # receipt credit applied exactly once
        assert plugin._cache[key][0].pending is False


class TestOnTxDropped:
    """A pending tx whose nonce got consumed by a *different* tx must
    flip to the terminal 'dropped' state — not stay pending forever and
    not look like a revert."""

    def _pending(self, **overrides) -> Transaction:
        base = dict(
            chain_id=1, hash="0x" + "ab" * 32, block_number=0,
            timestamp=1700, nonce=5, from_addr=ADDR, to_addr="0xbeef",
            value_wei=0, gas_used=0, gas_price_wei=2 * 10**9,
            method_id="", input_data="0x", success=True, pending=True,
            raw_signed="0xdeadbeef",
        )
        base.update(overrides)
        return Transaction(**base)

    def test_marks_dropped_and_clears_raw(self, qtbot, tmp_qeth):
        plugin = TransactionsPlugin()
        qtbot.addWidget(plugin.widget())
        plugin.DROP_READING_MIN_SPACING_S = 0   # test the count, not the timing
        key = (ETH.chain_id, ADDR.lower())
        plugin._cache[key] = [self._pending()]
        plugin._disk_cache.save(*key, plugin._cache[key])

        h = plugin._cache[key][0].hash
        for _ in range(plugin.DROP_CONFIRM_READINGS):
            plugin._on_tx_dropped(ETH, h)

        tx = plugin._cache[key][0]
        assert tx.pending is False
        assert tx.dropped is True
        assert tx.success is True          # not a revert
        assert tx.raw_signed is None       # no point re-broadcasting a dead nonce
        # Disk round-trip preserves the dropped state.
        assert plugin._disk_cache.load(*key)[0].dropped is True

    def test_drop_emits_tx_dropped_signal(self, qtbot, tmp_qeth):
        """A finalised drop emits tx_dropped so a one-shot confirm-listener can
        stop waiting instead of leaking forever (5f)."""
        plugin = TransactionsPlugin()
        qtbot.addWidget(plugin.widget())
        plugin.DROP_READING_MIN_SPACING_S = 0
        key = (ETH.chain_id, ADDR.lower())
        plugin._cache[key] = [self._pending()]
        plugin._disk_cache.save(*key, plugin._cache[key])
        h = plugin._cache[key][0].hash
        emitted = []
        plugin.tx_dropped.connect(lambda chain, hh: emitted.append(hh))
        for _ in range(plugin.DROP_CONFIRM_READINGS):
            plugin._on_tx_dropped(ETH, h)
        assert emitted == [h]              # fired once, on the terminal drop

    def test_contradicting_still_pending_resets_the_count(self, qtbot, tmp_qeth):
        """dropped ×2, STILL PENDING, dropped ×2 — must NOT flip: the
        DROP_CONFIRM_READINGS guard counts CONSECUTIVE readings, and a
        contradicting still-open reading resets the tally. Without the reset
        the count is cumulative over the session and a flappy load-balanced
        RPC still falsely drops a pending tx, just more slowly."""
        plugin = TransactionsPlugin()
        qtbot.addWidget(plugin.widget())
        plugin.DROP_READING_MIN_SPACING_S = 0   # test the count, not the timing
        key = (ETH.chain_id, ADDR.lower())
        plugin._cache[key] = [self._pending()]
        plugin._disk_cache.save(*key, plugin._cache[key])
        h = plugin._cache[key][0].hash

        for _ in range(plugin.DROP_CONFIRM_READINGS - 1):
            plugin._on_tx_dropped(ETH, h)
        plugin._on_tx_still_pending(ETH, h)     # contradiction → tally resets
        for _ in range(plugin.DROP_CONFIRM_READINGS - 1):
            plugin._on_tx_dropped(ETH, h)
        assert plugin._cache[key][0].pending is True    # not believed yet
        plugin._on_tx_dropped(ETH, h)           # 3rd CONSECUTIVE reading
        assert plugin._cache[key][0].dropped is True

    def test_fast_ws_readings_are_rate_limited(self, qtbot, tmp_qeth,
                                                monkeypatch):
        """The ws watcher emits `dropped` every block (~2 s on an L2). Readings
        closer together than DROP_READING_MIN_SPACING_S must not each count, or
        a mined-but-receipt-lagging tx is falsely (and permanently) dropped
        before its receipt propagates. Only readings a poll interval apart
        count toward the threshold."""
        plugin = TransactionsPlugin()
        qtbot.addWidget(plugin.widget())
        key = (ETH.chain_id, ADDR.lower())
        plugin._cache[key] = [self._pending()]
        plugin._disk_cache.save(*key, plugin._cache[key])
        h = plugin._cache[key][0].hash

        clock = {"t": 1000.0}
        monkeypatch.setattr("time.monotonic", lambda: clock["t"])
        # A burst every 2 s — far more than DROP_CONFIRM_READINGS raw readings,
        # but all within one spacing window → only the first counts.
        for _ in range(10):
            plugin._on_tx_dropped(ETH, h)
            clock["t"] += 2.0
        assert plugin._cache[key][0].pending is True   # not believed on a burst

        # Now space them a full interval apart → the count advances and flips.
        for _ in range(plugin.DROP_CONFIRM_READINGS):
            clock["t"] += plugin.DROP_READING_MIN_SPACING_S
            plugin._on_tx_dropped(ETH, h)
        assert plugin._cache[key][0].dropped is True

    def test_watcher_probes_pending_txs_of_non_selected_accounts(
            self, qtbot, tmp_qeth):
        """The pending sweep walks the whole (chain, account) cache — a tx
        broadcast from account A must keep getting probed/re-broadcast after
        the user switches the UI to account B. Nothing in the tick may
        consult the selected address."""
        from types import SimpleNamespace
        from qeth.plugins.transactions import (
            PendingProbeWorker, PendingTxWatcher,
        )
        plugin = TransactionsPlugin()
        qtbot.addWidget(plugin.widget())
        spawned: list = []
        plugin.host = SimpleNamespace(
            chain_by_id=lambda cid: ETH if cid == ETH.chain_id else None,
            start_worker=spawned.append,
            selected_address="0x" + "99" * 20,   # a DIFFERENT account on screen
        )
        key = (ETH.chain_id, ADDR.lower())
        plugin._cache[key] = [self._pending()]

        watcher = PendingTxWatcher(plugin)
        watcher._tick()

        assert len(spawned) == 1
        worker = spawned[0]
        assert isinstance(worker, PendingProbeWorker)
        assert worker._tx_hash == plugin._cache[key][0].hash
        assert worker._raw == "0xdeadbeef"
        assert worker._rebroadcast is True

    def test_single_reading_keeps_it_pending(self, qtbot, tmp_qeth):
        # One "looks dropped" reading is unreliable behind a load-balanced RPC,
        # so the tx must stay pending for the next tick to re-check — not flip
        # to the terminal dropped state on the strength of a single null receipt.
        plugin = TransactionsPlugin()
        qtbot.addWidget(plugin.widget())
        key = (ETH.chain_id, ADDR.lower())
        plugin._cache[key] = [self._pending()]
        plugin._on_tx_dropped(ETH, plugin._cache[key][0].hash)
        assert plugin._cache[key][0].pending is True
        assert plugin._cache[key][0].dropped is False

    def test_dropped_glyph_distinct_from_revert(self, qtbot, tmp_qeth):
        plugin = TransactionsPlugin()
        panel = plugin.widget()
        qtbot.addWidget(panel)
        plugin.DROP_READING_MIN_SPACING_S = 0   # test the glyph, not the timing
        key = (ETH.chain_id, ADDR.lower())
        plugin._cache[key] = [self._pending()]
        panel.set_context(ETH, ADDR)
        panel.show_transactions(plugin._cache[key])
        plugin._rendered_for = key
        assert panel.table.item(0, 0).toolTip() == "Pending"

        h = plugin._cache[key][0].hash
        for _ in range(plugin.DROP_CONFIRM_READINGS):
            plugin._on_tx_dropped(ETH, h)
        assert panel.table.item(0, 0).toolTip().startswith("Dropped")   # not ✗


class TestPendingProbeWorker:
    """Receipt → nonce → re-broadcast diagnosis. We drive run()
    synchronously with a faked EthClient and capture the emitted
    signal."""

    HASH = "0x" + "ab" * 32

    def _worker(self, monkeypatch, *, receipt, latest_nonce, nonce=5,
                raw="0xraw", rebroadcast=True):
        import qeth.plugins.transactions as txmod

        sent: list = []

        class _FakeClient:
            def __init__(self, chain):
                pass

            def rpc(self, method, params):
                assert method == "eth_getTransactionReceipt"
                return receipt

            def get_transaction_count(self, address, block="pending"):
                assert block == "latest"
                # web3.py rejects non-checksum addresses — mimic that so
                # a regression (passing the lowercased from_addr straight
                # through) fails here instead of silently never dropping.
                from eth_utils import to_checksum_address
                if address != to_checksum_address(address):
                    raise ValueError("web3.py only accepts checksum addresses")
                return latest_nonce

            def send_raw_transaction(self, raw_tx):
                sent.append(raw_tx)
                return "0xresent"

        monkeypatch.setattr(txmod, "EthClient", _FakeClient)
        worker = txmod.PendingProbeWorker(
            ETH, self.HASH, ADDR, nonce, raw, rebroadcast,
        )
        return worker, sent

    def _capture(self, worker):
        out = {}
        worker.confirmed.connect(lambda c, h, r: out.update(kind="confirmed", r=r))
        worker.dropped.connect(lambda c, h: out.update(kind="dropped"))
        worker.still_pending.connect(lambda c, h: out.update(kind="pending"))
        worker.failed.connect(lambda c, h, m: out.update(kind="failed", msg=m))
        return out

    def test_receipt_present_confirms(self, qtbot, monkeypatch):
        worker, _ = self._worker(
            monkeypatch, receipt={"status": "0x1"}, latest_nonce=99,
        )
        out = self._capture(worker)
        worker.run()
        assert out["kind"] == "confirmed"

    def test_nonce_consumed_drops(self, qtbot, monkeypatch):
        # No receipt, but the account's mined nonce is already past ours.
        worker, sent = self._worker(
            monkeypatch, receipt=None, latest_nonce=6, nonce=5,
        )
        out = self._capture(worker)
        worker.run()
        assert out["kind"] == "dropped"
        assert sent == []          # never re-broadcast a dead nonce

    def test_open_nonce_rebroadcasts_and_stays_pending(self, qtbot, monkeypatch):
        worker, sent = self._worker(
            monkeypatch, receipt=None, latest_nonce=5, nonce=5,
            raw="0xRAW", rebroadcast=True,
        )
        out = self._capture(worker)
        worker.run()
        assert out["kind"] == "pending"
        assert sent == ["0xRAW"]   # re-pushed the stored raw bytes

    def test_rebroadcast_suppressed_when_not_requested(self, qtbot, monkeypatch):
        worker, sent = self._worker(
            monkeypatch, receipt=None, latest_nonce=5, nonce=5,
            rebroadcast=False,
        )
        out = self._capture(worker)
        worker.run()
        assert out["kind"] == "pending"
        assert sent == []          # capped / no raw → no re-send

    def test_rebroadcast_error_is_swallowed(self, qtbot, monkeypatch):
        import qeth.plugins.transactions as txmod

        class _FakeClient:
            def __init__(self, chain): pass
            def rpc(self, m, p): return None
            def get_transaction_count(self, a, block="pending"): return 5
            def send_raw_transaction(self, raw):
                raise Exception("already known")

        monkeypatch.setattr(txmod, "EthClient", _FakeClient)
        worker = txmod.PendingProbeWorker(ETH, self.HASH, ADDR, 5, "0xr", True)
        out = self._capture(worker)
        worker.run()
        assert out["kind"] == "pending"   # "already known" must not fail it

    def test_rebroadcasts_even_when_receipt_check_times_out(self, qtbot, monkeypatch):
        """The probe RPC itself failing (e.g. DRPC 408) is exactly when a
        dropped tx needs re-pushing — the re-broadcast must still fire,
        not be suppressed by the failed receipt lookup."""
        import qeth.plugins.transactions as txmod
        sent: list = []

        class _FlakyClient:
            def __init__(self, chain): pass
            def rpc(self, m, p):
                raise Exception("408 Client Error: Request Timeout")
            def send_raw_transaction(self, raw):
                sent.append(raw); return "0xresent"

        monkeypatch.setattr(txmod, "EthClient", _FlakyClient)
        worker = txmod.PendingProbeWorker(ETH, self.HASH, ADDR, 5, "0xRAW", True)
        out = self._capture(worker)
        worker.run()
        assert sent == ["0xRAW"]          # re-broadcast fired despite the timeout
        assert out["kind"] == "failed"    # …and the RPC trouble is still surfaced

    def test_no_rebroadcast_on_timeout_when_capped(self, qtbot, monkeypatch):
        import qeth.plugins.transactions as txmod
        sent: list = []

        class _FlakyClient:
            def __init__(self, chain): pass
            def rpc(self, m, p): raise Exception("timeout")
            def send_raw_transaction(self, raw): sent.append(raw)

        monkeypatch.setattr(txmod, "EthClient", _FlakyClient)
        # rebroadcast=False (cap reached / no raw) → don't re-push on failure.
        worker = txmod.PendingProbeWorker(ETH, self.HASH, ADDR, 5, "0xr", False)
        worker.run()
        assert sent == []


class TestTokensPlugin:
    def test_widget_returns_token_panel(self, tokens_plugin):
        from qeth.plugins.tokens import TokenListPanel
        assert isinstance(tokens_plugin.widget(), TokenListPanel)

    def test_action_widgets_are_panel_buttons(self, tokens_plugin):
        actions = tokens_plugin.action_widgets()
        panel = tokens_plugin.widget()
        # The plugin exposes exactly the panel's four +/-/star/eye buttons.
        assert panel.btn_add in actions
        assert panel.btn_hide in actions
        assert panel.btn_pin in actions
        assert panel.btn_show_all in actions

    def test_attach_starts_refresh_timer_and_lists_loader(self, tokens_plugin):
        host = _StubHost()
        tokens_plugin.attach(host)
        # Refresh timer running.
        assert tokens_plugin._refresh_timer is not None
        assert tokens_plugin._refresh_timer.isActive()
        # Lists loader handed to the host.
        assert tokens_plugin._lists_loader in host.started_workers

    def test_account_change_to_none_clears_panel(self, tokens_plugin):
        host = _StubHost(address=ADDR)
        tokens_plugin.attach(host)
        # Populate the panel so we can see clear() do something.
        tokens_plugin.widget().show_balances(ETH, 10**18, [], {})
        assert tokens_plugin.widget().table.rowCount() == 1

        tokens_plugin.on_account_changed(None)
        assert tokens_plugin.widget().table.rowCount() == 0
        assert tokens_plugin._displayed_view is None

    def test_show_all_toggle_sets_state(self, tokens_plugin):
        host = _StubHost()
        tokens_plugin.attach(host)
        assert tokens_plugin._show_all is False
        tokens_plugin._on_show_all_toggled(True)
        assert tokens_plugin._show_all is True

    def test_hide_token_persists_to_store(self, tokens_plugin):
        host = _StubHost()
        tokens_plugin.attach(host)
        scam = "0xdeadbeef00000000000000000000000000000001"
        tokens_plugin._on_hide_token(1, scam)
        assert tokens_plugin._store.is_hidden(1, scam)

    def test_pin_token_persists_to_store(self, tokens_plugin):
        host = _StubHost()
        tokens_plugin.attach(host)
        good = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
        tokens_plugin._on_pin_token(1, good)
        assert tokens_plugin._store.is_force_shown(1, good)

    def test_zero_balance_dropped_even_when_custom_or_pinned(
        self, tokens_plugin, monkeypatch,
    ):
        """Discovery drops any exactly-zero balance — including custom-added AND
        pinned (force-shown) tokens. Non-zero ones surface. ('pin'/'add' mean
        show-when-held, not show-a-zero.)"""
        host = _StubHost(address=ADDR)
        tokens_plugin.attach(host)
        tokens_plugin.widget()                       # build the panel
        czero = "0x" + "c0" * 20   # custom, zero
        cnon = "0x" + "c1" * 20    # custom, non-zero
        pzero = "0x" + "c2" * 20   # pinned, zero
        tokens_plugin._store.add_custom_token(1, czero)
        tokens_plugin._store.add_custom_token(1, cnon)
        tokens_plugin._store.force_show_token(1, pzero)

        view_key = (1, ADDR.lower())
        tokens_plugin._displayed_view = view_key
        captured: dict = {}
        monkeypatch.setattr(
            tokens_plugin, "_compute_visible_tokens",
            lambda chain, toks, prices, show_all=None: captured.update(t=toks) or [])
        pv = {
            "view_key": view_key, "chain": ETH, "address": ADDR, "native_wei": 0,
            "metadata": {czero: ("CZ", "Zero", 18), cnon: ("CN", "NonZero", 18),
                         pzero: ("PZ", "PinZero", 18)},
            "balances_raw": {czero: 0, cnon: 7, pzero: 0},
        }
        tokens_plugin._on_combined_ready(pv, 1, {})
        shown = {t.contract.lower() for t in captured["t"]}
        assert cnon in shown                       # non-zero surfaces
        assert czero not in shown                  # zero custom dropped
        assert pzero not in shown                  # zero pinned dropped too

    def test_custom_token_exempt_from_dust_filter(self, tokens_plugin):
        """A custom token with any non-zero balance shows even below the dust
        threshold; an ordinary dust token is filtered."""
        from decimal import Decimal
        from qeth.token_discovery import TokenBalance
        from qeth.pricing import Price
        host = _StubHost()
        tokens_plugin.attach(host)
        custom = "0x" + "ca" * 20
        ordinary = "0x" + "0d" * 20
        tokens_plugin._store.add_custom_token(1, custom)
        toks = [
            TokenBalance(contract=custom, symbol="CUS", name="Custom",
                         decimals=18, balance_raw=1),
            TokenBalance(contract=ordinary, symbol="ORD", name="Ordinary",
                         decimals=18, balance_raw=1),
        ]
        tiny = Price(price_usd=Decimal("0.00000001"), timestamp=0,
                     source="test")  # sub-dust value
        prices = {custom: tiny, ordinary: tiny}
        visible = {t.symbol
                   for t in tokens_plugin._compute_visible_tokens(ETH, toks, prices)}
        assert "CUS" in visible        # custom: shown despite dust value
        assert "ORD" not in visible    # ordinary dust token: filtered

    def test_visible_tokens_are_ordered_by_usd_value(self, tokens_plugin):
        """The list is sorted by USD value descending — balance × price, so a
        big holding of a cheap token ranks below a small holding of an
        expensive one. Mutation testing found NOTHING asserted the order:
        replacing the sort key's body with `return None` survived (every key
        equal keeps the input order), as did turning the `*` into `//`."""
        from decimal import Decimal
        from qeth.token_discovery import TokenBalance
        from qeth.pricing import Price
        tokens_plugin.attach(_StubHost())
        cheap = "0x" + "c1" * 20      # 1000 units @ $0.01  = $10
        mid = "0x" + "d1" * 20        # 5 units   @ $8       = $40
        dear = "0x" + "e1" * 20       # 1 unit   @ $100     = $100
        toks = [
            TokenBalance(contract=cheap, symbol="CHEAP", name="c", decimals=0,
                         balance_raw=1000),
            TokenBalance(contract=mid, symbol="MID", name="m", decimals=0,
                         balance_raw=5),
            TokenBalance(contract=dear, symbol="DEAR", name="d", decimals=0,
                         balance_raw=1),
        ]

        def _p(v):
            return Price(price_usd=Decimal(v), timestamp=0, source="test")

        prices = {cheap: _p("0.01"), mid: _p("8"), dear: _p("100")}
        order = [t.symbol for t in
                 tokens_plugin._compute_visible_tokens(ETH, toks, prices)]
        # Input order is CHEAP, MID, DEAR — so a no-op sort would leave it
        # unchanged and this assertion is what gives the test teeth.
        assert order == ["DEAR", "MID", "CHEAP"]

    def test_dust_filter_compares_balance_times_price(self, tokens_plugin):
        """The dust cut is balance × price against $0.01. Pinning the actual
        arithmetic: `//` in place of `*` survived mutation, and it inverts the
        decision for exactly this shape — a large balance of a near-worthless
        token floor-divides to a HUGE number and would be kept, while the
        genuinely valuable row is dropped."""
        from decimal import Decimal
        from qeth.token_discovery import TokenBalance
        from qeth.pricing import Price
        tokens_plugin.attach(_StubHost())
        worthless = "0x" + "17" * 20   # 1e6 units @ $1e-9 = $0.001 → dust
        valuable = "0x" + "18" * 20    # 1 unit    @ $5     = $5     → kept
        toks = [
            TokenBalance(contract=worthless, symbol="WORTH", name="w",
                         decimals=0, balance_raw=1_000_000),
            TokenBalance(contract=valuable, symbol="VAL", name="v",
                         decimals=0, balance_raw=1),
        ]
        prices = {
            worthless: Price(price_usd=Decimal("0.000000001"), timestamp=0,
                             source="test"),
            valuable: Price(price_usd=Decimal("5"), timestamp=0, source="test"),
        }
        visible = {t.symbol for t in
                   tokens_plugin._compute_visible_tokens(ETH, toks, prices)}
        assert visible == {"VAL"}

    def test_discovered_token_survives_gates_priced_and_unpriced(self, tokens_plugin):
        """An own-tx-discovered vault/LP token is dust-exempt when priced AND
        survives the unknown-unpriced drop when it has no price yet — unlike an
        ordinary token, which is dropped in both cases."""
        from decimal import Decimal
        from qeth.token_discovery import TokenBalance
        from qeth.pricing import Price
        tokens_plugin.attach(_StubHost())
        disc = "0x" + "d1" * 20
        ordinary = "0x" + "0d" * 20
        tokens_plugin._store.add_discovered_tokens(1, [disc])
        toks = [
            TokenBalance(contract=disc, symbol="YBWBTC", name="yb-WBTC",
                         decimals=18, balance_raw=1),
            TokenBalance(contract=ordinary, symbol="ORD", name="Ordinary",
                         decimals=18, balance_raw=1),
        ]
        tiny = Price(price_usd=Decimal("0.00000001"), timestamp=0, source="test")
        # (a) priced sub-dust → discovered shown, ordinary filtered
        vis = {t.symbol for t in tokens_plugin._compute_visible_tokens(
            ETH, toks, {disc: tiny, ordinary: tiny})}
        assert "YBWBTC" in vis and "ORD" not in vis
        # (b) no price at all → discovered still shown (own-tx recognised class)
        vis2 = {t.symbol for t in tokens_plugin._compute_visible_tokens(ETH, toks, {})}
        assert "YBWBTC" in vis2 and "ORD" not in vis2

    def test_mid_flight_discovery_forces_a_full_round(self, tokens_plugin, monkeypatch):
        """A token discovered WHILE the initial pipeline is in flight (the
        network vault scan almost always finishes then) must force a full
        discovery round — a plain _refresh short-circuits on the in-flight guard,
        so the new token wouldn't surface until the next tick / restart. With
        reset_view=False: the cold-start view is already showing its priority
        batch, and resetting it would re-blank the table with the 'Discovering
        tokens…' placeholder (the white flash) instead of reconciling in place."""
        host = _StubHost(address=ADDR)
        tokens_plugin.attach(host)
        cid = host.current_chain().chain_id
        view = (cid, ADDR.lower())
        tokens_plugin._displayed_view = view
        tokens_plugin._discovery_in_flight.add(view)     # a pipeline is running
        forced, plain = [], []
        monkeypatch.setattr(tokens_plugin, "_invalidate_view_and_refresh",
                            lambda reset_view=True: forced.append(reset_view))
        monkeypatch.setattr(tokens_plugin, "_refresh", lambda a: plain.append(a))
        tokens_plugin._on_own_tokens_discovered(cid, ["0x" + "ab" * 20])   # a NEW token
        assert forced == [False]       # full round forced past the in-flight
                                       # guard, without re-blanking the view
        assert plain == []             # not the short-circuiting plain refresh

    def test_recognised_unpriced_token_hides_after_grace_window(
        self, tokens_plugin, monkeypatch,
    ):
        """A recognised token the price source can't value (sUSD/EURT) shows only
        inside its grace window so a just-received token isn't hidden while its
        price loads — then hides once the window lapses, unless pinned."""
        import time
        from qeth.token_discovery import TokenBalance
        monkeypatch.setattr(tokens_plugin._token_lists, "is_known",
                            lambda cid, a: True)          # everything recognised
        known = "0x" + "ab" * 20
        toks = [TokenBalance(contract=known, symbol="SUSD", name="sUSD",
                             decimals=18, balance_raw=10 ** 18)]

        def vis():
            return {t.contract.lower()
                    for t in tokens_plugin._compute_visible_tokens(ETH, toks, {})}

        assert known in vis()            # first sighting → inside grace → shown
        # age the clock past the window
        tokens_plugin._unpriced_since[(1, known)] = (
            time.monotonic() - tokens_plugin.KNOWN_UNPRICED_GRACE_S - 1)
        assert known not in vis()        # window lapsed → hidden
        tokens_plugin._store.force_show_token(1, known)
        assert known in vis()            # pinned → shown regardless of price

    def test_fresh_wallet_sets_displayed_view_before_discovery(
        self, tokens_plugin,
    ):
        # Regression: imported / newly-added wallets had no cache,
        # so the early-render branch (which is the only place
        # _displayed_view was being set) didn't fire. Discovery
        # would complete, but _on_combined_ready's stale-results
        # guard then dropped the results — the panel never
        # rendered the new wallet's tokens.
        host = _StubHost(address=ADDR)
        tokens_plugin._token_lists._loaded = True   # don't gate on net
        tokens_plugin.attach(host)
        # No cache for ADDR yet (fresh-import scenario).
        assert tokens_plugin._wallet_cache.load(1, ADDR) is None
        # _refresh kicks discovery; we just verify the view was
        # registered so the subsequent on_combined_ready won't
        # consider its results stale.
        tokens_plugin._refresh(ADDR)
        assert tokens_plugin._displayed_view == (1, ADDR.lower())

    def test_revisiting_fresh_wallet_during_in_flight_discovery_clears_panel(
        self, tokens_plugin,
    ):
        # Click sequence: fresh wallet B (no cache) → wallet A
        # (any) → fresh wallet B again, all while B's first
        # discovery is still running. The in_flight guard used to
        # return early before _displayed_view + panel-clear ran —
        # so the panel would keep showing A's rows AND B's
        # eventually-completed discovery would be dropped as
        # stale. Both fixed: panel clears + displayed_view updates
        # even when piggy-backing on an existing in-flight pass.
        host = _StubHost(address=ADDR)
        tokens_plugin._token_lists._loaded = True
        tokens_plugin.attach(host)

        # First click on B → marks in-flight + sets displayed_view.
        B = ADDR
        tokens_plugin._refresh(B)
        assert tokens_plugin._displayed_view == (1, B.lower())
        assert (1, B.lower()) in tokens_plugin._discovery_in_flight

        # Simulate clicking wallet A by directly nudging displayed_view
        # to a different key (as A's _refresh would).
        A_key = (1, "0xa9d1e08c7793af67e9d92fe308d5697fb81d3e43")
        tokens_plugin._displayed_view = A_key

        # Second click on B while its discovery is still in flight.
        # _displayed_view MUST switch back to B (so the in-flight
        # result isn't dropped) and the panel MUST be cleared (so
        # A's rows don't linger on B's view).
        tokens_plugin.widget()  # ensure panel exists
        # Seed the panel with something so the clear is observable.
        tokens_plugin.widget().show_balances(
            host.current_chain(), 10**18, [], {},
        )
        assert tokens_plugin.widget().table.rowCount() >= 1

        tokens_plugin._refresh(B)
        assert tokens_plugin._displayed_view == (1, B.lower())
        # Panel cleared by show_message.
        assert tokens_plugin.widget().table.rowCount() == 0


class TestSiblingHeldContracts:
    """Cross-wallet token cross-check: when refreshing wallet B, we
    extend the multicall set with contracts that any of our OTHER
    wallets hold a positive balance of on the same chain. Catches
    intra-wallet transfers ahead of Blockscout's next discovery
    cycle (which can lag by minutes)."""

    USDC = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
    DAI = "0x6B175474E89094C44Da98b954EedeAC495271d0F"
    A = "0x7a16ff8270133f063aab6c9977183d9e72835428"
    B = "0xa9D1e08C7793af67e9d92fe308d5697FB81d3E43"

    def _populate(self, plugin, *, sibling_addr, contracts_with_balance,
                  contracts_zero=()):
        from qeth.plugins.tokens.wallet_cache import CachedToken, CachedWallet
        # Register the sibling as one of "our" accounts.
        plugin._store.add_account({
            "address": sibling_addr, "source": "watch_only",
            "label": "Sibling",
        })
        cw = CachedWallet(
            chain_id=1, address=sibling_addr.lower(),
            native_balance_wei=0,
        )
        for c in contracts_with_balance:
            cw.tokens.append(CachedToken(
                contract=c.lower(), symbol="X", name="X",
                decimals=6, logo_uri=None, balance_raw=1_000_000,
                price_usd=None, balance_updated=0, price_updated=0,
            ))
        for c in contracts_zero:
            cw.tokens.append(CachedToken(
                contract=c.lower(), symbol="X", name="X",
                decimals=6, logo_uri=None, balance_raw=0,
                price_usd=None, balance_updated=0, price_updated=0,
            ))
        plugin._wallet_cache.save(cw)

    def test_returns_contracts_held_by_other_wallets(
        self, tokens_plugin,
    ):
        self._populate(
            tokens_plugin, sibling_addr=self.B,
            contracts_with_balance=[self.USDC, self.DAI],
        )
        out = tokens_plugin._sibling_held_contracts(1, self.A)
        assert {c.lower() for c in out} == {
            self.USDC.lower(), self.DAI.lower(),
        }

    def test_excludes_self_address(self, tokens_plugin):
        # Cache the CURRENT wallet too — it must NOT appear in its
        # own sibling list (would cause double-counting).
        self._populate(
            tokens_plugin, sibling_addr=self.A,
            contracts_with_balance=[self.USDC],
        )
        out = tokens_plugin._sibling_held_contracts(1, self.A)
        assert out == set()

    def test_includes_zero_balance_holdings(self, tokens_plugin):
        # A wallet that recently sent its full USDC stash to another
        # of our wallets would have balance_raw = 0 in cache. If we
        # filtered those out, the recipient's cross-check would
        # never query USDC and we'd miss the inbound. Include them.
        self._populate(
            tokens_plugin, sibling_addr=self.B,
            contracts_with_balance=[self.USDC],
            contracts_zero=[self.DAI],
        )
        out = tokens_plugin._sibling_held_contracts(1, self.A)
        assert {c.lower() for c in out} == {
            self.USDC.lower(), self.DAI.lower(),
        }

    def test_scoped_to_chain_id(self, tokens_plugin):
        # Sibling caches are per (chain, address). A DAI holding on
        # mainnet must not leak into the Polygon multicall set.
        self._populate(
            tokens_plugin, sibling_addr=self.B,
            contracts_with_balance=[self.USDC],
        )
        out_polygon = tokens_plugin._sibling_held_contracts(137, self.A)
        assert out_polygon == set()

    def test_handles_no_other_wallets(self, tokens_plugin):
        # Only the current wallet in the store — must return empty,
        # never raise.
        tokens_plugin._store.add_account({
            "address": self.A, "source": "ledger", "label": "Me",
        })
        out = tokens_plugin._sibling_held_contracts(1, self.A)
        assert out == set()


class TestOwnHeldContractsAreRepriced:
    """A held token the explorer row-filter drops must still be re-priced.

    TokenListWorker keeps only known-or-pinned rows, so an unrecognised vault
    share (a yvCurve-… no curated list carries, not pinned/custom/discovered)
    never reached the multicall/price set. It still SHOWED — the cache is
    merged forward and the ws/reconcile path kept its balance honest — so its
    price froze at whatever _ensure_prices_for_unpriced fetched the one time it
    was unpriced. A vault share sat at its deposit-day value while the real
    share price climbed, until the user re-added it as a custom token.
    """

    VAULT = "0x22c64f32b5fea40d7d387ca875d079d80415f988"   # yvCurve-OUSD-crvUSD-f

    def _cache_vault_holding(self, plugin, *, price="1.01"):
        from qeth.plugins.tokens.wallet_cache import CachedToken, CachedWallet
        plugin._wallet_cache.save(CachedWallet(
            chain_id=1, address=ADDR.lower(), native_balance_wei=0,
            tokens=[CachedToken(
                contract=self.VAULT, symbol="yvCurve-OUSD-crvUSD-f",
                name="Curve OUSD-crvUSD Factory yVault", decimals=18,
                balance_raw=986_148_455_344_749_397_042,
                # Already priced once, so _ensure_prices_for_unpriced skips it:
                # the discovery round is the ONLY thing that can refresh it.
                price_usd=price, price_updated=1,
            )],
        ))

    def test_own_held_contracts_reads_the_cache(self, tokens_plugin):
        self._cache_vault_holding(tokens_plugin)
        out = tokens_plugin._own_held_contracts(1, ADDR)
        assert {c.lower() for c in out} == {self.VAULT}

    def test_own_held_contracts_scoped_to_chain_and_address(self, tokens_plugin):
        self._cache_vault_holding(tokens_plugin)
        assert tokens_plugin._own_held_contracts(137, ADDR) == set()
        assert tokens_plugin._own_held_contracts(1, "0x" + "ab" * 20) == set()

    def test_cached_holding_reaches_the_balance_and_price_workers(
        self, tokens_plugin, monkeypatch,
    ):
        """Drive the discovery pipeline end to end: the explorer returns the
        token filtered OUT (empty list), yet it must still land in the set the
        BalanceWorker reads and the PricesWorker quotes."""
        import time

        from qeth.plugins import tokens as tp
        from qeth.plugins.tokens.risk import RiskReport

        plugin = tokens_plugin
        self._cache_vault_holding(plugin)
        host = _StubHost(chain=ETH, address=ADDR)
        plugin.attach(host)
        # Past the "loading token lists" early return, with an empty index —
        # the vault share is in no curated list (that IS the bug's premise).
        plugin._token_lists._loaded = True
        # Trim the union to just our token: no top-N head, and pre-seed the
        # metadata + risk caches so the pipeline runs straight through to
        # prices instead of stopping at a neutralized MetadataWorker/RiskWorker.
        monkeypatch.setattr(plugin._top_tokens, "contracts", lambda cid: [])
        plugin._token_metadata.put_many(1, {self.VAULT: {
            "symbol": "yvCurve-OUSD-crvUSD-f", "name": "yVault", "decimals": 18,
        }})
        plugin._risk_cache.put_many(
            1, {self.VAULT: RiskReport(fetched_at=int(time.time()))})

        plugin._refresh(ADDR)
        tlw = next(w for w in host.started_workers
                   if isinstance(w, tp.TokenListWorker))
        # Everything from here is the DISCOVERY round. _refresh already
        # started its own BalanceWorker over the cached set (the cold-render
        # path); that one is not what regressed, so ignore what came before.
        mark = len(host.started_workers)
        # The explorer's row for the vault share was dropped by the
        # known-or-pinned filter — discovery reports nothing.
        tlw.fetched.emit(0, [])

        bw = next(w for w in host.started_workers[mark:]
                  if isinstance(w, tp.BalanceWorker))
        assert [c.lower() for c in bw.contracts] == [self.VAULT]

        bw.refreshed.emit(1, 0, {self.VAULT: 986_148_455_344_749_397_042},
                          100, {self.VAULT: 100})
        pw = next(w for w in host.started_workers[mark:]
                  if isinstance(w, tp.PricesWorker))
        assert self.VAULT in [c.lower() for c in pw.contracts]

    def test_failed_discovery_without_a_top_n_still_reads_balances(
        self, tokens_plugin, monkeypatch,
    ):
        """An indexer failure on a chain with no top-N head (Tron, whose
        TronGrid 429s bursts) must still read the native balance + known
        tokens directly — not leave the account blank with an error."""
        from qeth.plugins import tokens as tp

        plugin = tokens_plugin
        host = _StubHost(chain=ETH, address=ADDR)
        plugin.attach(host)
        plugin._token_lists._loaded = True
        monkeypatch.setattr(plugin._top_tokens, "contracts", lambda cid: [])
        plugin._refresh(ADDR)
        tlw = next(w for w in host.started_workers
                   if isinstance(w, tp.TokenListWorker))
        mark = len(host.started_workers)
        tlw.failed.emit("/v1/accounts/T…: HTTP 429")
        assert any(isinstance(w, tp.BalanceWorker)
                   for w in host.started_workers[mark:])
        assert any("Couldn't list this account's tokens" in text
                   for text, _ in host.status_calls)

    def test_fresh_price_overwrites_the_frozen_cached_one(self, tokens_plugin):
        """The other half: once a price DOES come back for it, it must replace
        the stale cached value rather than the cache fallback winning."""
        from decimal import Decimal

        from qeth.pricing import Price

        plugin = tokens_plugin
        self._cache_vault_holding(plugin, price="1.01")
        plugin._apply_fetched_prices(ETH, ADDR, {
            self.VAULT: Price(Decimal("1.4216"), 1_700_000_000, "defillama"),
        })
        cached = plugin._wallet_cache.load(1, ADDR)
        assert cached is not None
        assert cached.tokens[0].price_usd == "1.4216"
        assert cached.tokens[0].price_updated == 1_700_000_000


class TestCuratedListAsDiscoverySource:
    """Token lists (Uniswap/CoinGecko/Curve/1inch) are exposed via
    ``TokenLists.addresses_for_chain`` and unioned into the
    multicall set — so a wallet that holds e.g. USDC will get it
    discovered even when Blockscout hasn't indexed it for that
    holder yet. Frame-style scan, but reusing the lists we already
    fetch + cache."""

    def test_addresses_for_chain_filters_by_chain(self):
        from qeth.token_discovery import TokenListEntry, TokenLists
        lists = TokenLists()
        lists._index = {
            (1, "0xa"): TokenListEntry(
                chain_id=1, address="0xa", symbol="USDC", name="USDC",
                decimals=6, source="t",
            ),
            (1, "0xb"): TokenListEntry(
                chain_id=1, address="0xb", symbol="DAI", name="DAI",
                decimals=18, source="t",
            ),
            (137, "0xc"): TokenListEntry(
                chain_id=137, address="0xc", symbol="USDT", name="USDT",
                decimals=6, source="t",
            ),
        }
        assert sorted(lists.addresses_for_chain(1)) == ["0xa", "0xb"]
        assert lists.addresses_for_chain(137) == ["0xc"]
        assert lists.addresses_for_chain(42161) == []

    def test_metadata_prefill_populates_cache_from_lists(
        self, tokens_plugin,
    ):
        # MetadataWorker is the slow path (multicall name/symbol/
        # decimals on chain). The curated lists already carry that
        # data — prefilling means MetadataWorker can be skipped
        # entirely for curated contracts on first refresh.
        from qeth.token_discovery import TokenListEntry
        usdc = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
        tokens_plugin._token_lists._index = {
            (1, usdc): TokenListEntry(
                chain_id=1, address=usdc, symbol="USDC",
                name="USD Coin", decimals=6, source="uniswap",
            ),
        }
        # Cache is empty before prefill.
        assert tokens_plugin._token_metadata.missing(1, [usdc]) == [usdc]
        tokens_plugin._prefill_metadata_from_token_lists()
        # And populated after.
        assert tokens_plugin._token_metadata.missing(1, [usdc]) == []
        got = tokens_plugin._token_metadata.get(1, usdc)
        assert got["symbol"] == "USDC"
        assert got["name"] == "USD Coin"
        assert got["decimals"] == 6

    def test_metadata_prefill_handles_no_lists_loaded(
        self, tokens_plugin,
    ):
        # Pre-load state must not raise — the empty index walks
        # cleanly and the cache stays untouched.
        tokens_plugin._token_lists._index = {}
        tokens_plugin._prefill_metadata_from_token_lists()
        assert tokens_plugin._token_metadata.missing(
            1, ["0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"]
        ) == ["0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"]


class TestReceiptTransferScan:
    """When a tx confirms, parse the receipt logs for ERC-20
    Transfer events whose from/to is one of our wallets. Those
    contracts join the next multicall set for the affected wallet —
    catches swap output tokens at chain-head speed instead of
    waiting minutes for Blockscout to index them."""

    TRANSFER_TOPIC0 = (
        "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
    )
    USDC = "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48"
    USDT = "0xdAC17F958D2ee523a2206206994597C13D831ec7"
    ME = "0x747e9Baf074A770655d0C2EF4A46dB83Ad1Ed93F"
    UNI_ROUTER = "0xE592427A0AEce92De3Edee1F18E0157C05861564"

    def _topic_addr(self, addr: str) -> str:
        # ERC-20 Transfer encodes addresses as 32-byte left-padded
        # hex strings in topics[1] / topics[2].
        return "0x" + "0" * 24 + addr[2:].lower()

    def _swap_receipt(self) -> dict:
        # Synthesised receipt: ME sends USDT to the router, gets
        # USDC back. The dust filter would still drop unrelated
        # transfers in real receipts; here we only assert which
        # contracts get extracted.
        return {
            "logs": [
                {
                    "address": self.USDT,
                    "topics": [
                        self.TRANSFER_TOPIC0,
                        self._topic_addr(self.ME),
                        self._topic_addr(self.UNI_ROUTER),
                    ],
                    "data": "0x" + "00" * 32,
                },
                {
                    "address": self.USDC,
                    "topics": [
                        self.TRANSFER_TOPIC0,
                        self._topic_addr(self.UNI_ROUTER),
                        self._topic_addr(self.ME),
                    ],
                    "data": "0x" + "00" * 32,
                },
            ],
        }

    def test_extracts_contracts_from_swap_receipt(self, tokens_plugin):
        tokens_plugin._store.add_account({
            "address": self.ME, "source": "hot", "label": "Me",
        })
        tokens_plugin.note_receipt_logs(ETH, self._swap_receipt())
        key = (ETH.chain_id, self.ME.lower())
        contracts = {c.lower() for c in tokens_plugin._receipt_contracts[key]}
        assert contracts == {self.USDC.lower(), self.USDT.lower()}

    def test_ignores_transfers_not_touching_our_wallets(
        self, tokens_plugin,
    ):
        # Two unrelated addresses — neither is in our store.
        other_a = "0x1111111111111111111111111111111111111111"
        other_b = "0x2222222222222222222222222222222222222222"
        receipt = {
            "logs": [{
                "address": self.USDC,
                "topics": [
                    self.TRANSFER_TOPIC0,
                    self._topic_addr(other_a),
                    self._topic_addr(other_b),
                ],
                "data": "0x" + "00" * 32,
            }],
        }
        tokens_plugin.note_receipt_logs(ETH, receipt)
        assert tokens_plugin._receipt_contracts == {}

    def test_ignores_erc721_transfers(self, tokens_plugin):
        # ERC-721 Transfer has the same selector but a 4th
        # indexed topic (the tokenId). len(topics)!=3 must skip.
        tokens_plugin._store.add_account({
            "address": self.ME, "source": "hot", "label": "Me",
        })
        nft = "0x1234567890123456789012345678901234567890"
        receipt = {
            "logs": [{
                "address": nft,
                "topics": [
                    self.TRANSFER_TOPIC0,
                    self._topic_addr(self.UNI_ROUTER),
                    self._topic_addr(self.ME),
                    "0x" + "00" * 31 + "01",  # tokenId
                ],
                "data": "0x",
            }],
        }
        tokens_plugin.note_receipt_logs(ETH, receipt)
        assert tokens_plugin._receipt_contracts == {}

    def test_handles_empty_or_missing_logs(self, tokens_plugin):
        # Three flavours of "nothing to do" — must all no-op
        # without raising.
        tokens_plugin.note_receipt_logs(ETH, {})
        tokens_plugin.note_receipt_logs(ETH, {"logs": []})
        tokens_plugin.note_receipt_logs(ETH, None)
        assert tokens_plugin._receipt_contracts == {}

    def test_curated_inbound_persists_without_prefilled_metadata(
        self, tokens_plugin, monkeypatch,
    ):
        # A recognised (curated) inbound token credited from a receipt must
        # persist to the wallet cache even when the on-chain metadata prefill
        # hasn't run — using the token-list entry's symbol/name/decimals — so
        # it doesn't show for one forced refresh then drop out again.
        from qeth.token_discovery import TokenListEntry
        token = "0x4e3fbd56cd56c3e72c1403e103b45db9da5b9d2b"   # CVX
        entry = TokenListEntry(
            chain_id=ETH.chain_id, address=token, symbol="CVX",
            name="Convex Token", decimals=18, source="test")
        monkeypatch.setattr(tokens_plugin._token_lists, "get",
                            lambda cid, a: entry if a.lower() == token else None)
        monkeypatch.setattr(tokens_plugin._token_metadata, "get",
                            lambda cid, a: None)   # prefill hasn't populated it
        tokens_plugin._ledger.apply_floor(
            ETH, self.ME.lower(), token, 100, 5 * 10 ** 18)
        cached = tokens_plugin._wallet_cache.load(ETH.chain_id, self.ME.lower())
        assert cached is not None
        held = next((t for t in cached.tokens
                     if t.contract.lower() == token), None)
        assert held is not None
        assert held.symbol == "CVX" and held.decimals == 18
        assert held.balance_raw == 5 * 10 ** 18

    def test_logless_receipt_from_our_wallet_refreshes_displayed_view(
        self, tokens_plugin, monkeypatch,
    ):
        """A confirmed tx changed the sender's NATIVE balance by
        construction (gas + value) even when it emitted no Transfer
        events — a plain send, or custom events only (TAC bridge /
        system-contract calls). The displayed view must refresh
        immediately, not wait for the 60 s sweep (the only floor on
        chains with no working ws)."""
        from types import SimpleNamespace
        tokens_plugin._store.add_account({
            "address": self.ME, "source": "hot", "label": "Me",
        })
        tokens_plugin.host = SimpleNamespace(
            selected_address=self.ME,
            current_chain=lambda: ETH,
        )
        called = []
        monkeypatch.setattr(tokens_plugin, "_invalidate_view_and_refresh",
                            lambda: called.append(True))
        tokens_plugin.note_receipt_logs(
            ETH, {"from": self.ME.lower(), "to": self.UNI_ROUTER.lower(),
                  "logs": []})
        assert called == [True]
        # …but a logless receipt between strangers must not refresh.
        called.clear()
        tokens_plugin.note_receipt_logs(
            ETH, {"from": "0x" + "11" * 20, "to": "0x" + "22" * 20,
                  "logs": []})
        assert called == []

    def test_handles_attributedict_receipt_from_web3py(self, tokens_plugin):
        # web3.py 7 returns receipts as AttributeDict which is a
        # Mapping but NOT a dict subclass. The earlier
        # ``isinstance(receipt, dict)`` early-return skipped every
        # real receipt — discovery never picked up the post-tx
        # balances. Real receipts must reach the loop.
        from web3.datastructures import AttributeDict
        tokens_plugin._store.add_account({
            "address": self.ME, "source": "hot", "label": "Me",
        })
        receipt = AttributeDict({
            "logs": [AttributeDict({
                "address": self.USDC,
                "topics": [
                    self.TRANSFER_TOPIC0,
                    self._topic_addr(self.UNI_ROUTER),
                    self._topic_addr(self.ME),
                ],
                "data": "0x" + "00" * 32,
            })],
        })
        tokens_plugin.note_receipt_logs(ETH, receipt)
        key = (ETH.chain_id, self.ME.lower())
        assert self.USDC.lower() in {
            c.lower() for c in tokens_plugin._receipt_contracts[key]
        }

    def test_handles_hexbytes_topics_from_web3py(self, tokens_plugin):
        # web3.py 7 returns log topics as HexBytes — str(HexBytes(b'…'))
        # is the BYTES literal, not the hex form. The earlier
        # str(topics[0]).lower() == TRANSFER_TOPIC0 check silently
        # never matched. Real receipts must work end-to-end.
        from hexbytes import HexBytes
        tokens_plugin._store.add_account({
            "address": self.ME, "source": "hot", "label": "Me",
        })
        receipt = {
            "logs": [{
                "address": self.USDT,
                "topics": [
                    HexBytes(self.TRANSFER_TOPIC0),
                    HexBytes(self._topic_addr(self.UNI_ROUTER)),
                    HexBytes(self._topic_addr(self.ME)),
                ],
                "data": HexBytes("0x" + "00" * 32),
            }],
        }
        tokens_plugin.note_receipt_logs(ETH, receipt)
        key = (ETH.chain_id, self.ME.lower())
        contracts = {c.lower() for c in tokens_plugin._receipt_contracts[key]}
        assert contracts == {self.USDT.lower()}

    def test_credits_received_tokens_directly_to_recipient_cache(
        self, tokens_plugin,
    ):
        # The user's exact failing case: sender wallet broadcasts a
        # USDT transfer to receiver wallet. After the receipt
        # confirms, the receiver's CACHE must hold USDT — even if
        # the receiver isn't the current view (so the next time
        # the user opens it, USDT is already there).
        from qeth.token_discovery import TokenListEntry
        USDT = "0xdac17f958d2ee523a2206206994597c13d831ec7"
        tokens_plugin._store.add_account({
            "address": self.ME, "source": "hot", "label": "Me",
        })
        # Curated entry → metadata prefill knows USDT.
        tokens_plugin._token_lists._index = {
            (1, USDT): TokenListEntry(
                chain_id=1, address=USDT, symbol="USDT",
                name="Tether USD", decimals=6, source="curated",
            ),
        }
        tokens_plugin._prefill_metadata_from_token_lists()

        # Synthesize a Transfer(ME ← someone, 500 USDT).
        # 500 * 1e6 = 500_000_000 = 0x1DCD6500 padded to 32 bytes.
        value_hex = "0x" + "0" * 56 + "1dcd6500"
        sender = "0xD4fB1AEC8bEEb79c66603016A7c204FCbAA56E3B"
        receipt = {
            "logs": [{
                "address": USDT,
                "topics": [
                    self.TRANSFER_TOPIC0,
                    self._topic_addr(sender),
                    self._topic_addr(self.ME),
                ],
                "data": value_hex,
            }],
        }
        tokens_plugin.note_receipt_logs(ETH, receipt)

        # Cache now has USDT @ 500_000_000 for ME.
        cached = tokens_plugin._wallet_cache.load(1, self.ME.lower())
        assert cached is not None
        usdt_entries = [t for t in cached.tokens
                        if t.contract.lower() == USDT.lower()]
        assert len(usdt_entries) == 1
        assert usdt_entries[0].balance_raw == 500_000_000
        assert usdt_entries[0].symbol == "USDT"

    def test_credit_bumps_existing_token_balance(self, tokens_plugin):
        # If the recipient already had some of this token cached,
        # apply the delta in place rather than appending a dup.
        from qeth.plugins.tokens.wallet_cache import CachedToken, CachedWallet
        USDT = "0xdac17f958d2ee523a2206206994597c13d831ec7"
        tokens_plugin._store.add_account({
            "address": self.ME, "source": "hot", "label": "Me",
        })
        # Pre-seed cache with 100 USDT.
        cw = CachedWallet(
            chain_id=1, address=self.ME.lower(),
            native_balance_wei=0,
        )
        cw.tokens.append(CachedToken(
            contract=USDT, symbol="USDT", name="Tether USD",
            decimals=6, logo_uri=None,
            balance_raw=100_000_000, price_usd=None,
            balance_updated=0, price_updated=0,
        ))
        tokens_plugin._wallet_cache.save(cw)

        # Receive another 500 USDT.
        value_hex = "0x" + "0" * 56 + "1dcd6500"
        receipt = {
            "logs": [{
                "address": USDT,
                "topics": [
                    self.TRANSFER_TOPIC0,
                    self._topic_addr(self.UNI_ROUTER),
                    self._topic_addr(self.ME),
                ],
                "data": value_hex,
            }],
        }
        tokens_plugin.note_receipt_logs(ETH, receipt)

        cached = tokens_plugin._wallet_cache.load(1, self.ME.lower())
        usdt_entries = [t for t in cached.tokens
                        if t.contract.lower() == USDT.lower()]
        assert len(usdt_entries) == 1  # no duplicate
        # 100 + 500 = 600 USDT raw.
        assert usdt_entries[0].balance_raw == 600_000_000

    def test_credit_skips_unknown_token_without_metadata(
        self, tokens_plugin,
    ):
        # If the inbound contract isn't in our metadata cache (not
        # curated, never seen), don't fabricate a CachedToken with
        # placeholder symbol/decimals — wait for the next full
        # discovery to fetch metadata properly.
        unknown = "0x" + "01" * 20
        tokens_plugin._store.add_account({
            "address": self.ME, "source": "hot", "label": "Me",
        })
        # Token_metadata cache empty (no prefill).
        value_hex = "0x" + "0" * 56 + "1dcd6500"
        receipt = {
            "logs": [{
                "address": unknown,
                "topics": [
                    self.TRANSFER_TOPIC0,
                    self._topic_addr(self.UNI_ROUTER),
                    self._topic_addr(self.ME),
                ],
                "data": value_hex,
            }],
        }
        tokens_plugin.note_receipt_logs(ETH, receipt)

        cached = tokens_plugin._wallet_cache.load(1, self.ME.lower())
        # Either no cache file at all OR an empty token list —
        # either way, no garbage entry was added.
        if cached is not None:
            assert not [t for t in cached.tokens
                        if t.contract.lower() == unknown.lower()]
        # And the contract IS stashed for the next discovery,
        # which will fetch metadata properly.
        key = (1, self.ME.lower())
        assert unknown in {
            c.lower() for c in tokens_plugin._receipt_contracts[key]
        }

    def test_receipt_extras_drained_into_discovery(self, tokens_plugin):
        # Stash some contracts under (chain, addr) directly, then
        # simulate on_discovered consuming them by popping the
        # same key. After pop, the dict shouldn't carry them.
        key = (ETH.chain_id, self.ME.lower())
        tokens_plugin._receipt_contracts[key] = {self.USDC, self.USDT}
        # Simulate on_discovered's drain.
        drained = tokens_plugin._receipt_contracts.pop(key, set())
        assert {c.lower() for c in drained} == {
            self.USDC.lower(), self.USDT.lower(),
        }
        assert key not in tokens_plugin._receipt_contracts


# --- WalletsPlugin ----------------------------------------------------------

@pytest.fixture
def wallets_plugin(qtbot, tmp_qeth):
    from qeth.store import Store
    from qeth.plugins.wallets import WalletsPlugin
    store = Store.load()
    plugin = WalletsPlugin(store)
    qtbot.addWidget(plugin.widget())
    return plugin


class TestWalletsTreeExpansion:
    """Switching the default account rebuilds the tree; the user's
    collapse/expand state must survive the rebuild (it used to be reset
    to all-expanded every time)."""

    def _plugin(self, qtbot, default):
        from qeth.store import Store
        from qeth.plugins.wallets import WalletsPlugin
        a1 = "0x" + "11" * 20
        a2 = "0x" + "22" * 20
        store = Store.load()
        store.accounts = [
            {"address": a1, "source": "ledger", "scheme": "Ledger Live", "label": ""},
            {"address": a2, "source": "ledger", "scheme": "Ledger Live", "label": ""},
        ]
        store.default_account = a1 if default == 1 else a2
        plugin = WalletsPlugin(store)
        qtbot.addWidget(plugin.widget())
        plugin._rebuild_tree()
        return plugin, store, a1, a2

    def test_collapsed_group_survives_default_switch(self, qtbot, tmp_qeth):
        plugin, store, a1, a2 = self._plugin(qtbot, default=1)
        tree = plugin._tree
        ledger_root = tree.topLevelItem(0)
        assert ledger_root.isExpanded()          # default: expanded on first build
        ledger_root.setExpanded(False)           # user collapses it
        # switching the default account triggers a rebuild
        store.default_account = a2
        plugin._rebuild_tree()
        assert tree.topLevelItem(0).isExpanded() is False   # stays collapsed

    def test_expanded_group_still_expands(self, qtbot, tmp_qeth):
        # the inverse: an expanded group stays expanded across rebuild
        plugin, store, a1, a2 = self._plugin(qtbot, default=1)
        store.default_account = a2
        plugin._rebuild_tree()
        assert plugin._tree.topLevelItem(0).isExpanded() is True

    def test_rebuild_restores_selection_not_default(self, qtbot, tmp_qeth):
        # A rebuild must keep the user's current selection, not jump to the
        # default account (5c).
        plugin, store, a1, a2 = self._plugin(qtbot, default=1)   # a1 is default
        assert plugin.select_address(a2)                         # user on a2
        assert plugin.selected_address == a2
        plugin._rebuild_tree()                                   # any trigger
        assert plugin.selected_address == a2                     # not a1

    def test_rebuild_preserving_selection_does_not_rebroadcast(
            self, qtbot, tmp_qeth):
        # A rebuild that KEEPS the same selection must not re-emit
        # selected_address_changed: every mounted plugin reloads that account on
        # the broadcast, and for ENS each reload drops the in-flight Helios
        # ownership proof — so a rebuild-heavy startup left the ✓ never landing
        # ("no checkbox, not every start"). The rebuild used to fire it twice
        # (None on clear, addr on restore).
        plugin, store, a1, a2 = self._plugin(qtbot, default=1)
        assert plugin.select_address(a2)
        emits: list = []
        plugin.selected_address_changed.connect(emits.append)
        plugin._rebuild_tree()
        assert emits == []                                       # stayed silent
        assert plugin.selected_address == a2

    def test_rebuild_dropping_selected_account_rebroadcasts(
            self, qtbot, tmp_qeth):
        # ...but when the selected account is GONE after the rebuild, the change
        # must still propagate so downstream panels stop showing it.
        plugin, store, a1, a2 = self._plugin(qtbot, default=1)
        assert plugin.select_address(a2)
        emits: list = []
        plugin.selected_address_changed.connect(emits.append)
        store.accounts = [a for a in store.accounts if a["address"] == a1]
        plugin._rebuild_tree()
        assert emits and emits[-1] != a2                         # a2 dropped

    def test_ens_reverse_updates_label_in_place_without_hijack(
            self, qtbot, tmp_qeth):
        # An async ENS reverse-lookup resolving updates the row label WITHOUT a
        # tree rebuild — so the view stays on whatever account the user is
        # reading, and the right-slot panels aren't churned (5c).
        from qeth.plugins.wallets import ACCOUNT_LABEL_ROLE
        plugin, store, a1, a2 = self._plugin(qtbot, default=1)   # a1 is default
        assert plugin.select_address(a2)                         # user on a2
        hijacks = []
        plugin.selected_address_changed.connect(hijacks.append)
        plugin._on_ens_label_resolved(a2, "alice.eth")           # resolves for a2
        assert plugin.selected_address == a2                     # no jump to a1
        assert hijacks == []                                     # no re-broadcast
        it = plugin._find_item(a2)
        assert it is not None and it.data(0, ACCOUNT_LABEL_ROLE) == "alice.eth"


class TestWalletsTreeHidesEmptyRoots:
    """A source's root row (Ledger / Hot wallet / Watch only) shows only when
    it has accounts — an empty '(0)' root is noise. With no accounts the tree
    is empty; the Add button (not a root) is the discovery affordance."""

    def _roots(self, plugin):
        tree = plugin._tree
        return [tree.topLevelItem(i).text(0)
                for i in range(tree.topLevelItemCount())]

    def _plugin(self, qtbot, accounts):
        from qeth.store import Store
        from qeth.plugins.wallets import WalletsPlugin
        store = Store.load()
        store.accounts = accounts
        plugin = WalletsPlugin(store)
        qtbot.addWidget(plugin.widget())
        plugin._rebuild_tree()
        return plugin

    def test_empty_store_gives_empty_tree(self, qtbot, tmp_qeth):
        assert self._plugin(qtbot, [])._tree.topLevelItemCount() == 0

    def test_only_the_populated_root_shows(self, qtbot, tmp_qeth):
        # Only a hot wallet → no empty "Ledger (0)" / "Watch only (0)" roots.
        plugin = self._plugin(qtbot, [
            {"address": "0x" + "11" * 20, "source": "hot", "label": ""},
        ])
        roots = self._roots(plugin)
        assert len(roots) == 1 and roots[0].startswith("Hot wallet")

    def test_all_three_show_when_all_populated(self, qtbot, tmp_qeth):
        plugin = self._plugin(qtbot, [
            {"address": "0x" + "11" * 20, "source": "ledger",
             "scheme": "Ledger Live", "label": ""},
            {"address": "0x" + "22" * 20, "source": "hot", "label": ""},
            {"address": "0x" + "33" * 20, "source": "watch_only", "label": ""},
        ])
        roots = self._roots(plugin)
        assert [r.split(" (")[0] for r in roots] == [
            "Ledger", "Hot wallet", "Watch only"]


class TestWalletsFindBar:
    """Browser-style Ctrl+F find bar in the Accounts tab: filters the tree to
    rows whose label OR address contains the typed text (case-insensitive),
    force-expanding matched branches and hiding empty ones, restoring the
    collapse state on clear — all without churning the selection broadcast."""

    def _plugin(self, qtbot):
        from qeth.store import Store
        from qeth.plugins.wallets import WalletsPlugin
        a1 = "0x" + "11" * 20
        a2 = "0x" + "22" * 20
        store = Store.load()
        # a1 lives in a grouped Ledger branch and carries a label; a2 in a
        # flat Hot-wallet branch. Distinct branches let us assert a whole
        # branch hides when none of its accounts match.
        store.accounts = [
            {"address": a1, "source": "ledger", "scheme": "Ledger Live",
             "label": "Treasury"},
            {"address": a2, "source": "hot", "label": ""},
        ]
        store.default_account = a1
        plugin = WalletsPlugin(store)
        qtbot.addWidget(plugin.widget())
        plugin._rebuild_tree()
        return plugin, a1, a2

    def _root_of(self, plugin, addr):
        """The top-level branch root above ``addr``'s leaf."""
        it = plugin._find_item(addr)
        assert it is not None
        while it.parent() is not None:
            it = it.parent()
        return it

    def test_filter_matches_address_case_insensitive(self, qtbot, tmp_qeth):
        plugin, a1, a2 = self._plugin(qtbot)
        plugin._search_edit.setText("2222")          # only a2's address
        assert plugin._find_item(a2).isHidden() is False
        assert plugin._find_item(a1).isHidden() is True

    def test_filter_matches_label(self, qtbot, tmp_qeth):
        plugin, a1, a2 = self._plugin(qtbot)
        plugin._search_edit.setText("treas")         # vs stored "Treasury"
        assert plugin._find_item(a1).isHidden() is False
        assert plugin._find_item(a2).isHidden() is True

    def test_nonmatching_branch_hides_and_clear_restores(self, qtbot, tmp_qeth):
        plugin, a1, a2 = self._plugin(qtbot)
        plugin._search_edit.setText("1111")          # only a1 (Ledger) matches
        assert self._root_of(plugin, a2).isHidden() is True   # Hot root hidden
        assert self._root_of(plugin, a1).isHidden() is False
        plugin._search_edit.setText("")              # clear → restore all
        assert self._root_of(plugin, a2).isHidden() is False
        assert plugin._find_item(a1).isHidden() is False
        assert plugin._find_item(a2).isHidden() is False

    def test_ctrl_f_shows_and_escape_hides_and_clears(self, qtbot, tmp_qeth):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        plugin, a1, a2 = self._plugin(qtbot)
        plugin.widget().show()                       # for reliable key delivery
        plugin.act_find.trigger()                    # Ctrl+F
        assert plugin._search_edit.isHidden() is False
        assert plugin.act_search.isChecked() is True
        plugin._search_edit.setText("1111")
        assert plugin._find_item(a2).isHidden() is True
        QTest.keyClick(plugin._search_edit, Qt.Key.Key_Escape)
        assert plugin._search_edit.isHidden() is True
        assert plugin._filter_text == ""
        assert plugin.act_search.isChecked() is False
        assert plugin._find_item(a1).isHidden() is False
        assert plugin._find_item(a2).isHidden() is False

    def test_toggle_button_action_syncs_both_ways(self, qtbot, tmp_qeth):
        plugin, a1, a2 = self._plugin(qtbot)
        # The Search button is the last bottom-row widget.
        search_btn = plugin.action_widgets()[-1]
        assert search_btn.isCheckable()
        search_btn.click()                           # open via the button
        assert plugin._search_edit.isHidden() is False
        assert plugin.act_search.isChecked() is True
        plugin.act_search.setChecked(False)          # close via the action
        assert plugin._search_edit.isHidden() is True
        assert search_btn.isChecked() is False

    def test_filter_survives_rebuild_without_rebroadcast(self, qtbot, tmp_qeth):
        plugin, a1, a2 = self._plugin(qtbot)
        assert plugin.select_address(a2)             # user reads a2
        emits: list = []
        plugin.selected_address_changed.connect(emits.append)
        plugin._search_edit.setText("1111")          # hides a2 (still current)
        plugin._rebuild_tree()                        # async trigger mid-filter
        # Filter re-applied after the rebuild.
        assert plugin._find_item(a2).isHidden() is True
        assert plugin._find_item(a1).isHidden() is False
        # Selection preserved (recovered from currentItem) — not jumped to the
        # default — and NOT re-broadcast (the Helios-drop churn).
        assert emits == []
        assert plugin._last_emitted == a2
        cur = plugin._tree.currentItem()
        assert cur is not None and cur.data(0, Qt.ItemDataRole.UserRole) == a2

    def test_match_force_expands_then_clear_restores_collapse(
            self, qtbot, tmp_qeth):
        plugin, a1, a2 = self._plugin(qtbot)
        ledger_root = self._root_of(plugin, a1)
        ledger_root.setExpanded(False)               # user collapses the branch
        assert ledger_root.isExpanded() is False
        plugin._search_edit.setText("1111")          # matches a1 inside Ledger
        assert self._root_of(plugin, a1).isExpanded() is True   # forced open
        plugin._search_edit.setText("")              # clear
        assert self._root_of(plugin, a1).isExpanded() is False  # collapse back
        # A rebuild WHILE filtered must snapshot the true (collapsed) state, not
        # the forced-open one, so clearing afterwards still restores collapse.
        self._root_of(plugin, a1).setExpanded(False)
        plugin._search_edit.setText("1111")
        plugin._rebuild_tree()
        plugin._search_edit.setText("")
        assert self._root_of(plugin, a1).isExpanded() is False

    def test_arrow_keys_walk_matches_and_broadcast(self, qtbot, tmp_qeth):
        # Up/Down in the find field move the selection through the visible
        # matches (so the user watches each account's balances load) and
        # broadcast the newly-selected account. a1 (Ledger) precedes a2 (Hot).
        plugin, a1, a2 = self._plugin(qtbot)
        plugin._search_edit.setText("0x")            # matches both addresses
        assert plugin.selected_address == a1         # default selection
        emits: list = []
        plugin.selected_address_changed.connect(emits.append)
        plugin._search_edit.navigate.emit(1)         # Down → a2
        assert plugin.selected_address == a2
        assert emits[-1] == a2
        plugin._search_edit.navigate.emit(-1)        # Up → back to a1
        assert plugin.selected_address == a1
        assert emits[-1] == a1
        plugin._search_edit.navigate.emit(-1)        # Up at top → clamps
        assert plugin.selected_address == a1

    def test_arrow_navigation_skips_filtered_out_rows(self, qtbot, tmp_qeth):
        # The current row (a1, the default) is hidden by the filter; Down enters
        # the visible set from the top — landing on the sole match, a2.
        plugin, a1, a2 = self._plugin(qtbot)
        plugin._search_edit.setText("2222")          # only a2 matches
        assert plugin._find_item(a1).isHidden() is True
        plugin._search_edit.navigate.emit(1)         # Down
        assert plugin.selected_address == a2
        plugin._search_edit.navigate.emit(1)         # Down again → clamps on a2
        assert plugin.selected_address == a2

    def test_down_arrow_key_moves_selection(self, qtbot, tmp_qeth):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        plugin, a1, a2 = self._plugin(qtbot)
        plugin.widget().show()                       # for reliable key delivery
        plugin.act_find.trigger()                    # Ctrl+F
        plugin._search_edit.setText("0x")            # matches both
        QTest.keyClick(plugin._search_edit, Qt.Key.Key_Down)
        assert plugin.selected_address == a2


class TestPerDeviceTrees:
    """Grouped sources (ledger/qr) split into one subtree per DEVICE, keyed on
    the record's tree id. Each subtree row keeps the scheme+path text and gains
    a renameable label pill (TREE_LABEL_ROLE)."""

    A1 = "0x" + "11" * 20
    A2 = "0x" + "22" * 20
    B1 = "0x" + "33" * 20

    def _plugin(self, qtbot, accounts, tree_labels=None):
        from qeth.store import Store
        from qeth.plugins.wallets import WalletsPlugin
        store = Store.load()
        store.accounts = list(accounts)
        store.tree_labels = dict(tree_labels or {})
        store.default_account = accounts[0]["address"] if accounts else None
        plugin = WalletsPlugin(store)
        qtbot.addWidget(plugin.widget())
        plugin._rebuild_tree()
        return plugin, store

    def _two_tree_accounts(self):
        led = lambda addr, path, tid: {                       # noqa: E731
            "address": addr, "path": path, "source": "ledger",
            "scheme": "Ledger Live", "tree": tid, "label": ""}
        return [
            led(self.A1, "44'/60'/0'/0/0", "0xa"),
            led(self.A2, "44'/60'/1'/0/0", "0xa"),   # same device
            led(self.B1, "44'/60'/0'/0/0", "0xb"),   # different device
        ]

    def _subtrees(self, plugin):
        root = plugin._tree.topLevelItem(0)
        return [root.child(i) for i in range(root.childCount())]

    def test_two_trees_two_rows(self, qtbot, tmp_qeth):
        plugin, _ = self._plugin(qtbot, self._two_tree_accounts(),
                                 {"ledger/0xa": "Nano", "ledger/0xb": "Blue"})
        from qeth.plugins.wallets import TREE_KEY_ROLE, TREE_LABEL_ROLE
        subs = self._subtrees(plugin)
        assert len(subs) == 2                              # split per device
        # Same text (scheme+path), distinct keys + label pills.
        assert subs[0].text(0) == subs[1].text(0)
        assert [s.data(0, TREE_KEY_ROLE) for s in subs] == [
            "ledger/0xa", "ledger/0xb"]
        assert [s.data(0, TREE_LABEL_ROLE) for s in subs] == ["Nano", "Blue"]

    def test_unstamped_records_stay_one_row(self, qtbot, tmp_qeth):
        # No tree id → the old scheme-grouped behaviour (one row), no pill.
        plugin, _ = self._plugin(qtbot, [
            {"address": self.A1, "path": "44'/60'/0'/0/0", "source": "ledger",
             "scheme": "Ledger Live", "label": ""},
            {"address": self.A2, "path": "44'/60'/1'/0/0", "source": "ledger",
             "scheme": "Ledger Live", "label": ""},
        ])
        from qeth.plugins.wallets import TREE_KEY_ROLE
        subs = self._subtrees(plugin)
        assert len(subs) == 1
        assert subs[0].data(0, TREE_KEY_ROLE) is None

    def test_per_tree_expansion_survives_rebuild(self, qtbot, tmp_qeth):
        plugin, _ = self._plugin(qtbot, self._two_tree_accounts(),
                                 {"ledger/0xa": "Nano", "ledger/0xb": "Blue"})
        subs = self._subtrees(plugin)
        subs[0].setExpanded(False)                         # collapse first tree
        subs[1].setExpanded(True)
        plugin._rebuild_tree()
        subs = self._subtrees(plugin)
        assert subs[0].isExpanded() is False               # stays collapsed
        assert subs[1].isExpanded() is True                # twin unaffected

    def test_tree_row_selection_enables_only_label(self, qtbot, tmp_qeth):
        plugin, _ = self._plugin(qtbot, self._two_tree_accounts(),
                                 {"ledger/0xa": "Nano", "ledger/0xb": "Blue"})
        grp = self._subtrees(plugin)[0]
        plugin._tree.setCurrentItem(grp)                   # select the tree row
        assert plugin.selected_addresses() == []           # not an account
        assert plugin._selected_tree_key() == "ledger/0xa"
        assert plugin.act_label.isEnabled() is True
        assert plugin.act_copy.isEnabled() is False
        assert plugin.act_sign.isEnabled() is False
        assert plugin.act_connect.isEnabled() is False
        assert plugin.act_remove.isEnabled() is False

    def test_rename_updates_pill_and_empty_resets_to_default(
            self, qtbot, tmp_qeth, monkeypatch):
        import qeth.plugins.wallets as wmod
        from types import SimpleNamespace
        from qeth.plugins.wallets import TREE_LABEL_ROLE
        plugin, store = self._plugin(qtbot, self._two_tree_accounts(),
                                     {"ledger/0xa": "Nano", "ledger/0xb": "Blue"})
        plugin.host = SimpleNamespace(status_message=lambda *a, **k: None)
        plugin._tree.setCurrentItem(self._subtrees(plugin)[0])
        # Rename to a custom label.
        monkeypatch.setattr(wmod, "prompt_text", lambda *a, **k: ("Cold Ledger", True))
        plugin._edit_label()
        assert store.tree_labels["ledger/0xa"] == "Cold Ledger"
        assert self._subtrees(plugin)[0].data(0, TREE_LABEL_ROLE) == "Cold Ledger"
        # Empty input resets to the default derived from the anchor address.
        plugin._tree.setCurrentItem(self._subtrees(plugin)[0])
        monkeypatch.setattr(wmod, "prompt_text", lambda *a, **k: ("   ", True))
        plugin._edit_label()
        assert store.tree_labels["ledger/0xa"] == self.A1[:6] + "…"

    def test_context_menu_on_tree_row_has_edit_label(
            self, qtbot, tmp_qeth, monkeypatch):
        import qeth.plugins.wallets as wmod
        from types import SimpleNamespace as SN
        from PySide6.QtCore import QPoint

        class _FakeMenu:
            last = None

            def __init__(self, *a, **k):
                self.items: list[str] = []
                _FakeMenu.last = self

            def addAction(self, *a, **k):
                if len(a) == 1 and hasattr(a[0], "text"):
                    self.items.append(a[0].text().replace("&", ""))
                    return a[0]
                self.items.append(str(a[-1]).replace("&", ""))
                return SN(triggered=SN(connect=lambda *a, **k: None))

            def addSeparator(self):
                pass

            def exec(self, *a, **k):
                return None

        plugin, _ = self._plugin(qtbot, self._two_tree_accounts(),
                                 {"ledger/0xa": "Nano", "ledger/0xb": "Blue"})
        plugin._tree.setCurrentItem(self._subtrees(plugin)[0])
        monkeypatch.setattr(wmod, "QMenu", _FakeMenu)
        plugin._on_tree_context_menu(QPoint(0, 0))
        assert "Edit Label…" in _FakeMenu.last.items

    def test_find_bar_matches_tree_label(self, qtbot, tmp_qeth):
        from qeth.plugins.wallets import ACCOUNT_PATH_ROLE  # noqa: F401
        plugin, _ = self._plugin(qtbot, self._two_tree_accounts(),
                                 {"ledger/0xa": "Treasury", "ledger/0xb": "Blue"})
        plugin._search_edit.setText("treasury")            # matches tree 0xa label
        subs = self._subtrees(plugin)
        # The Treasury subtree shows with all its leaves; the other hides.
        assert subs[0].isHidden() is False
        assert all(not subs[0].child(i).isHidden()
                   for i in range(subs[0].childCount()))
        assert subs[1].isHidden() is True


class TestTokensStartupNonBlocking:
    """Pin the no-wait-for-token-lists startup behaviour: when the
    wallet cache holds tokens for the selected view, the panel must
    render them straight away, even when the curated token lists
    haven't loaded yet (slow network)."""

    def test_cached_wallet_renders_before_lists_load(self, qtbot, tmp_qeth):
        from qeth.plugins.tokens import TokensPlugin
        from qeth.plugins.tokens.wallet_cache import CachedToken, CachedWallet, WalletCache

        # Pre-populate the wallet cache for a real ledger account.
        wallet_addr = "0x7a16ff8270133f063aab6c9977183d9e72835428"
        WalletCache().save(CachedWallet(
            chain_id=1,
            address=wallet_addr,
            native_balance_wei=10**18,
            tokens=[
                CachedToken(
                    contract="0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48",
                    symbol="USDC", name="USD Coin", decimals=6,
                    balance_raw=1_000_000,
                ),
            ],
        ))

        from qeth.store import Store
        store = Store.load()
        plugin = TokensPlugin(store)

        class _StubHost:
            selected_address = wallet_addr
            def current_chain(self):
                from qeth.chains import DEFAULT_CHAINS
                return next(c for c in DEFAULT_CHAINS if c.chain_id == 1)
            def start_worker(self, w):
                pass   # don't actually start network workers
            def status_message(self, *a, **kw):
                pass

        plugin.attach(_StubHost())
        qtbot.addWidget(plugin.widget())

        # Crucial: lists haven't loaded (the test fixture neutralized
        # the TokenListsLoader worker). Without the cached-render
        # branch, the panel would sit on "Loading token lists…".
        assert plugin._token_lists.loaded is False
        plugin.on_account_changed(wallet_addr)

        # Native + cached ERC-20 → 2 rows immediately.
        assert plugin.widget().table.rowCount() == 2
        # And specifically the USDC symbol made it onto the table.
        symbols = [
            plugin.widget().table.item(r, 0).text()
            for r in range(plugin.widget().table.rowCount())
        ]
        assert "USDC" in symbols


class TestWalletsPlugin:
    def test_widget_holds_tree(self, wallets_plugin):
        from PySide6.QtWidgets import QTreeWidget
        wallets_plugin.widget()
        assert isinstance(wallets_plugin._tree, QTreeWidget)
        # The tree now fills the whole panel — no bottom details panel.
        assert wallets_plugin._details is None

    def test_action_widgets_are_account_buttons(self, wallets_plugin):
        # Add / Copy / Remove plus the per-account Sign / QR / Label /
        # Connect icon buttons and the find-bar Search toggle mount on the
        # slot's bottom row.
        wallets_plugin.widget()  # ensure the buttons are built
        actions = wallets_plugin.action_widgets()
        assert actions == wallets_plugin._account_buttons
        # Add, Copy, Remove, Sign, QR, Label, Connect, Search.
        assert len(actions) == 8

    def test_account_buttons_mirror_action_enabled(self, wallets_plugin):
        # Copy/Remove are QPushButtons (styled like the Tokens Send
        # button), no longer QToolButton.setDefaultAction — so their
        # enabled state is wired to the action via enabledChanged. Guard
        # that wiring: the buttons must track the actions both ways.
        wallets_plugin.widget()
        _add, copy_btn, remove_btn = wallets_plugin.action_widgets()[:3]
        assert not copy_btn.isEnabled() and not remove_btn.isEnabled()
        wallets_plugin.act_copy.setEnabled(True)
        wallets_plugin.act_remove.setEnabled(True)
        assert copy_btn.isEnabled() and remove_btn.isEnabled()
        wallets_plugin.act_copy.setEnabled(False)
        assert not copy_btn.isEnabled()

    def test_actions_are_wired(self, wallets_plugin):
        assert wallets_plugin.act_add is not None
        assert wallets_plugin.act_copy is not None
        assert wallets_plugin.act_remove is not None
        # Copy/Remove start disabled (no selection yet).
        assert not wallets_plugin.act_copy.isEnabled()
        assert not wallets_plugin.act_remove.isEnabled()

    def test_selection_emits_address_signal(self, qtbot, wallets_plugin):
        addr = "0x7a16ff8270133f063aab6c9977183d9e72835428"
        wallets_plugin._store.add_account({
            "address": addr, "path": "44'/60'/0'/0/0",
            "source": "ledger", "scheme": "BIP-44", "label": "",
        })
        wallets_plugin.rebuild_tree()
        matches = wallets_plugin._tree.findItems(
            addr, Qt.MatchContains | Qt.MatchRecursive, 0
        )
        # rebuild_tree auto-selects the default account (the one we
        # just added). Clear so the test can re-select it and observe
        # the signal firing.
        wallets_plugin._tree.clearSelection()
        with qtbot.waitSignal(
            wallets_plugin.selected_address_changed, timeout=500
        ) as blocker:
            wallets_plugin._tree.setCurrentItem(matches[0])
        assert blocker.args == [addr]

    def test_clearing_selection_emits_none(self, qtbot, wallets_plugin):
        addr = "0x7a16ff8270133f063aab6c9977183d9e72835428"
        wallets_plugin._store.add_account({
            "address": addr, "path": "44'/60'/0'/0/0",
            "source": "ledger", "scheme": "BIP-44", "label": "",
        })
        wallets_plugin.rebuild_tree()
        matches = wallets_plugin._tree.findItems(
            addr, Qt.MatchContains | Qt.MatchRecursive, 0
        )
        wallets_plugin._tree.setCurrentItem(matches[0])
        with qtbot.waitSignal(
            wallets_plugin.selected_address_changed, timeout=500
        ) as blocker:
            wallets_plugin._tree.clearSelection()
        assert blocker.args == [None]

    def test_select_address_focuses_matching_leaf(self, qtbot, wallets_plugin):
        """``select_address`` is what MainWindow calls after a
        broadcast so the user lands on the from account. Walks the
        tree and sets currentItem to the matching leaf. Case-
        insensitive to be lenient with whatever case the request
        carried."""
        addr1 = "0x7a16ff8270133f063aab6c9977183d9e72835428"
        addr2 = "0x" + "11" * 20
        wallets_plugin._store.add_account({
            "address": addr1, "path": "44'/60'/0'/0/0",
            "source": "ledger", "scheme": "BIP-44", "label": "",
        })
        wallets_plugin._store.add_account({
            "address": addr2, "path": "44'/60'/0'/0/1",
            "source": "ledger", "scheme": "BIP-44", "label": "",
        })
        wallets_plugin.rebuild_tree()
        # Select addr2 first, then explicitly switch to addr1 via
        # the API under test.
        matches = wallets_plugin._tree.findItems(
            addr2, Qt.MatchContains | Qt.MatchRecursive, 0
        )
        wallets_plugin._tree.setCurrentItem(matches[0])
        assert wallets_plugin.selected_address == addr2

        assert wallets_plugin.select_address(addr1.upper()) is True
        # Selection moved to addr1.
        assert wallets_plugin.selected_address == addr1

    def test_select_address_returns_false_when_missing(self, wallets_plugin):
        """Unknown address → no selection change, returns False."""
        addr = "0x7a16ff8270133f063aab6c9977183d9e72835428"
        wallets_plugin._store.add_account({
            "address": addr, "path": "44'/60'/0'/0/0",
            "source": "ledger", "scheme": "BIP-44", "label": "",
        })
        wallets_plugin.rebuild_tree()
        ghost = "0x" + "ff" * 20
        assert wallets_plugin.select_address(ghost) is False
        # Original selection (default account) preserved.
        assert wallets_plugin.selected_address == addr

    def test_select_address_with_empty_string(self, wallets_plugin):
        """Defensive: empty / None addr can come from
        ``req.from_addr`` if the request was malformed; should be a
        clean False, not an exception."""
        assert wallets_plugin.select_address("") is False

    def test_double_click_sets_default(self, qtbot, wallets_plugin):
        """Double-click on an address leaf connects it to the
        browser (sets it as the store's default_account). Same
        action as the button + right-click menu item; just the
        no-friction path."""
        addr1 = "0x7a16ff8270133f063aab6c9977183d9e72835428"
        addr2 = "0x" + "11" * 20
        wallets_plugin._store.add_account({
            "address": addr1, "path": "44'/60'/0'/0/0",
            "source": "ledger", "scheme": "BIP-44", "label": "",
        })
        wallets_plugin._store.add_account({
            "address": addr2, "path": "44'/60'/0'/0/1",
            "source": "ledger", "scheme": "BIP-44", "label": "",
        })
        wallets_plugin.rebuild_tree()
        # default starts as addr1 (first-added). Double-click addr2.
        assert wallets_plugin._store.default_account == addr1
        matches = wallets_plugin._tree.findItems(
            addr2, Qt.MatchContains | Qt.MatchRecursive, 0
        )
        wallets_plugin._on_tree_double_clicked(matches[0], 0)
        assert wallets_plugin._store.default_account == addr2

    def test_double_click_on_group_row_is_noop(self, qtbot, wallets_plugin):
        """Group rows ("Ledger", scheme subgroups) don't carry an
        address — double-click does nothing."""
        addr = "0x7a16ff8270133f063aab6c9977183d9e72835428"
        wallets_plugin._store.add_account({
            "address": addr, "path": "44'/60'/0'/0/0",
            "source": "ledger", "scheme": "BIP-44", "label": "",
        })
        wallets_plugin.rebuild_tree()
        ledger_root = wallets_plugin._tree.topLevelItem(0)
        # Should not raise. Default stays.
        wallets_plugin._on_tree_double_clicked(ledger_root, 0)
        assert wallets_plugin._store.default_account == addr

    def test_add_watch_only_dialog_accepts_valid_address(self, qtbot, tmp_qeth):
        """Lower-case input is checksum-normalised on accept; the
        result_account() dict has the right shape for
        Store.add_account."""
        from qeth.plugins.wallets import AddWatchOnlyDialog
        dlg = AddWatchOnlyDialog(set())
        qtbot.addWidget(dlg)
        addr_lower = "0x7a16ff8270133f063aab6c9977183d9e72835428"
        dlg.address_edit.setText(addr_lower)
        dlg.label_edit.setText("Treasury")
        # Add button enables once the address parses.
        assert dlg.add_btn.isEnabled()
        dlg._on_accept()
        acct = dlg.result_account()
        # EIP-55 mixed case applied.
        assert acct["address"] == "0x7a16fF8270133F063aAb6C9977183D9e72835428"
        assert acct["source"] == "watch_only"
        assert acct["label"] == "Treasury"

    def test_add_watch_only_dialog_rejects_duplicates(self, qtbot, tmp_qeth):
        """Address already in the wallet → error shown; dialog does
        not accept."""
        from qeth.plugins.wallets import AddWatchOnlyDialog
        existing = {"0x7a16fF8270133F063aAb6C9977183D9e72835428"}
        dlg = AddWatchOnlyDialog(existing)
        qtbot.addWidget(dlg)
        dlg.address_edit.setText(
            "0x7a16ff8270133f063aab6c9977183d9e72835428"
        )
        dlg._on_accept()
        # ``isVisible`` returns False under the offscreen platform
        # plugin (no real display), so check the inverse of the
        # underlying setVisible call.
        assert not dlg.error_lbl.isHidden()
        assert "already" in dlg.error_lbl.text().lower()

    def test_add_watch_only_dialog_rejects_garbage_input(self, qtbot, tmp_qeth):
        """Add button stays disabled for malformed input."""
        from qeth.plugins.wallets import AddWatchOnlyDialog
        dlg = AddWatchOnlyDialog(set())
        qtbot.addWidget(dlg)
        dlg.address_edit.setText("not an address")
        assert not dlg.add_btn.isEnabled()

    def test_add_watch_only_dialog_fills_label_from_ens(self, qtbot, tmp_qeth):
        """When ENS reverse-resolution returns a verified name, the
        Label field is auto-populated — unless the user has typed
        their own label first, in which case we never overwrite."""
        from qeth.plugins.wallets import AddWatchOnlyDialog
        dlg = AddWatchOnlyDialog(set())
        qtbot.addWidget(dlg)
        addr = "0xd8dA6BF26964aF9D7eEd9e03E53415D37aA96045"
        dlg.address_edit.setText(addr)
        # Simulate the worker resolving by calling the slot directly.
        dlg._on_ens_reverse(addr, "vitalik.eth")
        assert dlg.label_edit.text() == "vitalik.eth"

    def test_add_watch_only_dialog_does_not_overwrite_user_label(
        self, qtbot, tmp_qeth,
    ):
        from qeth.plugins.wallets import AddWatchOnlyDialog
        dlg = AddWatchOnlyDialog(set())
        qtbot.addWidget(dlg)
        addr = "0xd8dA6BF26964aF9D7eEd9e03E53415D37aA96045"
        dlg.address_edit.setText(addr)
        dlg.label_edit.setText("My label")
        dlg._on_ens_reverse(addr, "vitalik.eth")
        assert dlg.label_edit.text() == "My label"

    def test_add_watch_only_dialog_resolves_ens_name(self, qtbot, tmp_qeth):
        """Typing an ENS name forward-resolves to an address: Add enables,
        the resolved address shows, the name pre-fills the Label, and accept
        stores the resolved (checksummed) address — not the name text."""
        from qeth.plugins.wallets import AddWatchOnlyDialog
        dlg = AddWatchOnlyDialog(set())
        qtbot.addWidget(dlg)
        dlg.address_edit.setText("vitalik.eth")
        # A name (not a 0x address) leaves Add disabled until it resolves.
        assert not dlg.add_btn.isEnabled()
        dlg._on_ens_forward(
            "vitalik.eth", "0xd8dA6BF26964aF9D7eEd9e03E53415D37aA96045")
        assert dlg.add_btn.isEnabled()
        assert dlg.resolved_lbl.isVisibleTo(dlg)
        assert dlg.label_edit.text() == "vitalik.eth"   # default label
        dlg._on_accept()
        acct = dlg.result_account()
        assert acct["address"] == "0xd8dA6BF26964aF9D7eEd9e03E53415D37aA96045"
        assert acct["source"] == "watch_only"

    def test_add_watch_only_dialog_unresolved_ens_stays_disabled(
        self, qtbot, tmp_qeth,
    ):
        from qeth.plugins.wallets import AddWatchOnlyDialog
        dlg = AddWatchOnlyDialog(set())
        qtbot.addWidget(dlg)
        dlg.address_edit.setText("does-not-exist-zzz.eth")
        dlg._on_ens_forward("does-not-exist-zzz.eth", "")   # empty = not found
        assert not dlg.add_btn.isEnabled()
        assert dlg.resolved_lbl.isVisibleTo(dlg)                 # shows "not found"

    def test_add_watch_only_dialog_ignores_stale_ens_result(
        self, qtbot, tmp_qeth,
    ):
        """If the user has typed a different address by the time
        the lookup returns, the result for the old address must be
        ignored — otherwise stale results would clobber the label
        the user is currently expecting."""
        from qeth.plugins.wallets import AddWatchOnlyDialog
        dlg = AddWatchOnlyDialog(set())
        qtbot.addWidget(dlg)
        dlg.address_edit.setText("0x" + "11" * 20)
        # Resolver returns a name for a now-stale address.
        dlg._on_ens_reverse(
            "0xd8dA6BF26964aF9D7eEd9e03E53415D37aA96045", "vitalik.eth",
        )
        assert dlg.label_edit.text() == ""

    def test_watch_only_appears_in_tree(self, qtbot, wallets_plugin):
        """After _add_watch_only persists an account, _rebuild_tree
        surfaces it under the "Watch only (N)" group."""
        wallets_plugin._store.add_account({
            "address": "0x" + "11" * 20,
            "source": "watch_only",
            "label": "Cold storage",
        })
        wallets_plugin.rebuild_tree()
        # Walk top-level items to find the "Watch only (1)" group.
        groups = [
            wallets_plugin._tree.topLevelItem(i).text(0)
            for i in range(wallets_plugin._tree.topLevelItemCount())
        ]
        assert any(g.startswith("Watch only (1)") for g in groups), groups

    def test_watch_only_disables_connect_to_browser(self, qtbot, wallets_plugin):
        """The Connect-to-browser action must be off for watch-only
        accounts — they have no signing key, so dapps that try to
        sign from them would fail mid-flow. Better to gate up front.
        Sign is gated the same way; QR / Label stay available."""
        wallets_plugin.widget()
        addr = "0x" + "22" * 20
        wallets_plugin._store.add_account({
            "address": addr, "source": "watch_only", "label": "",
        })
        wallets_plugin.rebuild_tree()
        # Simulate selecting the watch-only leaf.
        wallets_plugin.select_address(addr)
        assert not wallets_plugin.act_connect.isEnabled()
        assert not wallets_plugin.act_sign.isEnabled()
        assert wallets_plugin.act_qr.isEnabled()
        assert wallets_plugin.act_label.isEnabled()

    def test_context_menu_mirrors_account_buttons(
        self, qtbot, wallets_plugin, monkeypatch,
    ):
        """The tree right-click menu offers every per-account action that
        the button row below does: Copy / Sign / QR / Label / Connect, plus
        Add and Remove. Sign/QR/Label used to have buttons but no menu
        entry. The per-account items reuse the buttons' QActions so their
        enabled state matches (Sign off for watch-only)."""
        import qeth.plugins.wallets as wmod
        from types import SimpleNamespace
        from PySide6.QtCore import QPoint

        class _FakeMenu:
            last: "_FakeMenu | None" = None

            def __init__(self, *a, **k):
                self.items: list[str] = []
                _FakeMenu.last = self

            def addAction(self, *a, **k):
                if len(a) == 1 and hasattr(a[0], "text"):   # addAction(QAction)
                    act = a[0]
                    self.items.append(act.text().replace("&", ""))
                    return act
                self.items.append(str(a[-1]).replace("&", ""))   # (icon, text)
                return SimpleNamespace(
                    triggered=SimpleNamespace(connect=lambda *a, **k: None))

            def addSeparator(self):
                pass

            def exec(self, *a, **k):
                return None

        plugin = wallets_plugin
        plugin.widget()
        other = "0x" + "44" * 20                      # first-added → the default
        addr = "0x" + "33" * 20                       # ledger → signing-capable
        for a in (other, addr):
            plugin._store.add_account({"address": a, "source": "ledger",
                                       "scheme": "Ledger Live", "label": ""})
        plugin.rebuild_tree()
        plugin.select_address(addr)                    # not the default → Connect shows

        monkeypatch.setattr(wmod, "QMenu", _FakeMenu)
        plugin._on_tree_context_menu(QPoint(0, 0))
        items = _FakeMenu.last.items
        for expected in ("Add Account", "Copy Address", "Sign Message…",
                         "Show QR / Info…", "Edit Label…",
                         "Connect to Browser", "Remove Account"):
            assert expected in items, (expected, items)

    def test_add_hot_wallet_dialog_gating(self, qtbot, tmp_qeth):
        """Walks the Add button's enable/disable through every
        gate: empty field, bad key, bad passphrase, mismatched
        passphrase, short passphrase, all-valid."""
        from qeth.plugins.wallets import AddHotWalletDialog
        dlg = AddHotWalletDialog()
        qtbot.addWidget(dlg)

        # Everything empty.
        assert not dlg.gen_btn.isEnabled()

        # Bad private key — disabled with a hint in match_lbl.
        dlg.pk_edit.setText("not a key")
        assert not dlg.gen_btn.isEnabled()
        assert "64 hex" in dlg.match_lbl.text()

        # Valid private key but no passphrase yet.
        dlg.pk_edit.setText("a" * 64)
        assert not dlg.gen_btn.isEnabled()

        # Short passphrase: disabled. Length feedback goes in the
        # inline ``pass_status_lbl`` next to the form, not the
        # bottom match_lbl, so the user sees it as they type.
        dlg.pass1_edit.setText("short")
        dlg.pass2_edit.setText("short")
        assert not dlg.gen_btn.isEnabled()
        assert "5/8" in dlg.pass_status_lbl.text()

        # Mismatched: different hint, still inline.
        dlg.pass1_edit.setText("longenoughpass")
        dlg.pass2_edit.setText("longenoughpasS")
        assert not dlg.gen_btn.isEnabled()
        assert "don't match" in dlg.pass_status_lbl.text()

        # All valid → enabled, inline says "ok".
        dlg.pass1_edit.setText("longenoughpass")
        dlg.pass2_edit.setText("longenoughpass")
        assert dlg.gen_btn.isEnabled()
        assert "ok" in dlg.pass_status_lbl.text().lower()
        assert dlg.match_lbl.text() == ""

    def test_add_hot_wallet_dialog_dice_fills_field(self, qtbot, tmp_qeth):
        """Clicking the dice button populates the private-key
        field with a 64-char hex value."""
        from qeth.plugins.wallets import AddHotWalletDialog
        dlg = AddHotWalletDialog()
        qtbot.addWidget(dlg)
        assert dlg.pk_edit.text() == ""
        dlg.dice_btn.click()
        text = dlg.pk_edit.text()
        assert len(text) == 64
        # All hex characters.
        int(text, 16)

    def test_add_ledger_dialog_constructs(self, qtbot, wallets_plugin):
        """Smoke test for the Add account dialog. The dialog is built
        lazily on button click, so an undeclared import (the
        QComboBox import that went missing in the wallets-plugin
        refactor) only blew up when the user actually tried to add
        an account. Constructing it directly here catches that
        whole class of bug at test time."""
        from qeth.chains import DEFAULT_CHAINS
        from qeth.plugins.wallets import AddLedgerDialog
        dlg = AddLedgerDialog(DEFAULT_CHAINS[0])
        qtbot.addWidget(dlg)

    def test_selected_accounts_are_returned_in_display_order(self, qtbot):
        """Accounts are added in the order they appear in the list, not the
        arbitrary order of QListWidget.selectedItems()."""
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QListWidgetItem
        from qeth.chains import DEFAULT_CHAINS
        from qeth.ledger import DiscoveredAccount
        from qeth.plugins.wallets import AddLedgerDialog
        dlg = AddLedgerDialog(DEFAULT_CHAINS[0])
        qtbot.addWidget(dlg)
        for i in range(3):
            it = QListWidgetItem(f"row{i}")
            it.setData(Qt.ItemDataRole.UserRole,
                       DiscoveredAccount(address=f"0x{i}", path=f"p{i}",
                                         index=i, nonce=1))
            dlg.results.addItem(it)
        for i in (2, 0, 1):                      # select out of order
            dlg.results.item(i).setSelected(True)
        assert [a.index for a in dlg.selected_accounts()] == [0, 1, 2]

    def test_already_added_row_is_greyed_and_excluded(self, qtbot):
        """A scanned address already held in this branch shows in the list but
        greyed out (non-selectable), and never enters the add batch — while a
        new, used address is still pre-selected."""
        from PySide6.QtCore import Qt
        from qeth.chains import DEFAULT_CHAINS
        from qeth.ledger import DiscoveredAccount
        from qeth.plugins.wallets import AddLedgerDialog

        have = "0x" + "aa" * 20
        fresh = "0x" + "bb" * 20
        dlg = AddLedgerDialog(DEFAULT_CHAINS[0],
                              existing_addresses={have.upper()})   # case-insensitive
        qtbot.addWidget(dlg)
        dlg._kick_ens_for_row = lambda *a, **k: None    # no ENS worker in a unit test

        dlg._on_found(DiscoveredAccount(address=have, path="p0", index=0, nonce=5))
        dlg._on_found(DiscoveredAccount(address=fresh, path="p1", index=1, nonce=5))

        greyed, new = dlg.results.item(0), dlg.results.item(1)
        assert "already added" in greyed.text()
        assert greyed.flags() == Qt.ItemFlag.NoItemFlags   # muted + non-selectable
        assert not greyed.isSelected()
        assert new.isSelected()                            # used → pre-selected
        # only the new account is handed to add_account
        assert [a.address for a in dlg.selected_accounts()] == [fresh]


class TestDetailsEventsView:
    """The transaction-details events list: decode receipt logs, default
    to Transfer/Approval events touching our wallets, toggle to show all,
    prefix known tokens with their symbol."""

    def _dialog(self, qtbot, *, token_info=None):
        from unittest.mock import MagicMock
        from qeth.plugins.transactions import TransactionDetailsDialog
        tx = Transaction(
            chain_id=1, hash="0x" + "aa" * 32, block_number=1, timestamp=1700,
            nonce=1, from_addr=ADDR, to_addr="0x" + "22" * 20, value_wei=0,
            gas_used=21000, gas_price_wei=10**9, method_id="", input_data="0x",
            success=True,
        )
        abi_cache = MagicMock()
        abi_cache.load.return_value = None   # nothing cached → fetch path
        dlg = TransactionDetailsDialog(
            tx, ETH, abi_source=MagicMock(), abi_cache=abi_cache,
            start_worker=lambda w: None,
            token_info=token_info or (lambda cid, a: None),
            icon_cache=None, native_price_usd=None, known_addresses=[ADDR],
        )
        qtbot.addWidget(dlg)
        return dlg

    def _logs(self, address=None):
        from qeth.abi import _TRANSFER_TOPIC, _APPROVAL_TOPIC
        def ta(a): return "0x" + "00" * 12 + a[2:]
        usdc = address or "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
        return [
            # Transfer TO us — should pass the default filter.
            {"address": usdc, "topics": [_TRANSFER_TOPIC, ta("0x" + "bb" * 20),
                                          ta(ADDR)], "data": "0x" + f"{100:064x}"},
            # Approval between two strangers — filtered out by default.
            {"address": usdc, "topics": [_APPROVAL_TOPIC, ta("0x" + "cc" * 20),
                                          ta("0x" + "dd" * 20)],
             "data": "0x" + f"{5:064x}"},
            # Unknown event — only shown under "show all", rendered raw.
            {"address": "0x" + "ee" * 20, "topics": ["0x" + "de" * 32], "data": "0x"},
        ]

    def test_events_live_in_their_own_tab(self, qtbot, tmp_qeth):
        from PySide6.QtWidgets import QTabWidget
        dlg = self._dialog(qtbot)
        tabs = dlg.findChild(QTabWidget)
        assert tabs is not None
        assert [tabs.tabText(i) for i in range(tabs.count())] == [
            "&Details", "&Events"]

    def test_default_filters_to_our_transfers(self, qtbot, tmp_qeth):
        dlg = self._dialog(qtbot)
        dlg._events.set_logs(self._logs())
        text = dlg._events.events_view.toPlainText()
        assert "Transfer(" in text
        assert ADDR.lower() in text.lower()
        assert "Approval(" not in text          # stranger approval hidden
        assert "unknown event" not in text       # unknown hidden by default
        assert dlg._events.show_all_events_btn.isEnabled()

    def test_show_all_reveals_every_event(self, qtbot, tmp_qeth):
        dlg = self._dialog(qtbot)
        dlg._events.set_logs(self._logs())
        dlg._events._on_show_all_events(True)
        text = dlg._events.events_view.toPlainText()
        assert "Transfer(" in text
        assert "Approval(" in text               # now visible
        assert "unknown event" in text           # raw fallback

    def test_show_all_names_unknown_event_once_abi_arrives(self, qtbot, tmp_qeth):
        from qeth.abi import _event_topic0
        dlg = self._dialog(qtbot)
        contract = "0x" + "ee" * 20
        topic = _event_topic0("Deposit(address,uint256)")
        log = {"address": contract,
               "topics": [topic, "0x" + "00" * 12 + ADDR[2:]],
               "data": "0x" + f"{42:064x}"}
        dlg._events.set_logs([log])
        dlg._events._on_show_all_events(True)
        # Not cached → renders raw and a fetch is kicked for the contract.
        assert "unknown event" in dlg._events.events_view.toPlainText()
        assert contract in dlg._events._abi_inflight
        # Simulate the ABI landing → the event is named + decoded.
        abi = [{"type": "event", "name": "Deposit", "anonymous": False,
                "inputs": [
                    {"name": "dst", "type": "address", "indexed": True},
                    {"name": "wad", "type": "uint256", "indexed": False}]}]
        dlg._events._on_event_abi_ready(contract, abi)
        text = dlg._events.events_view.toPlainText()
        assert "Deposit(" in text and "dst" in text and "wad" in text
        assert "unknown event" not in text

    def test_event_amounts_get_human_readable_comment(self, qtbot, tmp_qeth):
        from types import SimpleNamespace
        usdc = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
        token_info = lambda cid, a: (
            SimpleNamespace(symbol="USDC", decimals=6)
            if a.lower() == usdc else None
        )
        dlg = self._dialog(qtbot, token_info=token_info)
        from qeth.abi import _TRANSFER_TOPIC, _APPROVAL_TOPIC
        def ta(a): return "0x" + "00" * 12 + a[2:]
        max_uint = (1 << 256) - 1
        dlg._events.set_logs([
            {"address": usdc, "topics": [_TRANSFER_TOPIC, ta("0x" + "bb" * 20),
                                          ta(ADDR)], "data": "0x" + f"{5_000_000:064x}"},
            {"address": usdc, "topics": [_APPROVAL_TOPIC, ta(ADDR),
                                          ta("0x" + "cc" * 20)],
             "data": "0x" + f"{max_uint:064x}"},
        ])
        text = dlg._events.events_view.toPlainText()
        assert "# 5 USDC" in text                 # transfer amount
        assert "# unlimited USDC" in text          # max approval

    def test_known_token_gets_symbol_prefix(self, qtbot, tmp_qeth):
        from types import SimpleNamespace
        usdc = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
        token_info = lambda cid, a: (
            SimpleNamespace(symbol="USDC") if a.lower() == usdc else None
        )
        dlg = self._dialog(qtbot, token_info=token_info)
        dlg._events.set_logs(self._logs())
        assert "USDC" in dlg._events.events_view.toPlainText()

    def test_unlisted_token_gets_its_onchain_symbol(self, qtbot, tmp_qeth):
        """A vault / LP / freshly-deployed / user-pinned token is on no curated
        list, and used to render as a bare 40-hex address. Its on-chain
        symbol() — cached in TokenMetadataCache — names it instead."""
        vault = "0x651d4b8168488fa163d85304662e8278d4c55baa"
        dlg = self._dialog(qtbot)                       # token_info knows nothing
        dlg._events._token_meta.put_many(
            1, {vault: {"symbol": "ybBTC", "name": "Yield Basis BTC",
                        "decimals": 18}})
        dlg._events.set_logs(self._logs(address=vault))
        assert "ybBTC" in dlg._events.events_view.toPlainText()

    def test_unlisted_symbol_is_italic_not_bold(self, qtbot, tmp_qeth):
        """An on-chain symbol is SELF-REPORTED and forgeable — poisoning spam
        names itself USDC — so it renders italic (the Approvals soft-label
        convention), while a curated token stays bold. The weight is the whole
        signal; showing both the same way would launder an unverified name."""
        from PySide6.QtGui import QFont
        from types import SimpleNamespace
        listed = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
        spoof = "0x651d4b8168488fa163d85304662e8278d4c55baa"

        def weights(dlg, sym):
            out = []
            doc = dlg._events.events_view.document()
            block = doc.firstBlock()
            while block.isValid():
                it = block.begin()
                while not it.atEnd():
                    frag = it.fragment()
                    if frag.isValid() and sym in frag.text():
                        cf = frag.charFormat()
                        out.append((cf.fontWeight() >= QFont.Bold, cf.fontItalic()))
                    it += 1
                block = block.next()
            return out

        dlg = self._dialog(qtbot, token_info=lambda cid, a: (
            SimpleNamespace(symbol="USDC") if a.lower() == listed else None))
        dlg._events._token_meta.put_many(
            1, {spoof: {"symbol": "USDT", "name": "n", "decimals": 6}})
        dlg._events.set_logs(self._logs(address=listed)
                             + self._logs(address=spoof))
        assert (True, False) in weights(dlg, "USDC")     # curated → bold
        assert (False, True) in weights(dlg, "USDT")     # self-reported → italic


class _SimList:
    """Live filtered view over a worker list, exposing only the entries
    of ``cls`` (the dialogs also start AbiFetch / GasSuggestion workers on
    construction; tests want to count just the simulation ones)."""

    def __init__(self, backing, cls):
        self._backing = backing
        self._cls = cls

    def _items(self):
        return [w for w in self._backing if isinstance(w, self._cls)]

    def __len__(self):
        return len(self._items())

    def __iter__(self):
        return iter(self._items())

    def __getitem__(self, i):
        return self._items()[i]

    def __bool__(self):
        return bool(self._items())


class TestEventPreviewTab:
    """Send / dapp-Sign dialogs gain an 'Events' tab that previews the
    tx's logs via local revm simulation — lazy on tab-open, cached until
    the tx params change, and graceful when the fork engine is absent."""

    def _started(self):
        # The dialogs also kick AbiFetch / GasSuggestion workers on
        # construction; the helper returns only the simulation workers.
        from qeth.plugins.transactions import SimulateWorker
        all_workers: list = []
        sims = _SimList(all_workers, SimulateWorker)
        return sims, all_workers.append

    def _send(self, qtbot, started):
        from unittest.mock import MagicMock
        from qeth.plugins.transactions import SendTokenDialog
        abi_cache = MagicMock()
        abi_cache.load.return_value = None
        asset = {"symbol": "USDC", "decimals": 6, "is_native": False,
                 "contract": "0x" + "a0" * 20, "balance_raw": 10 ** 12}
        dlg = SendTokenDialog(
            asset, ETH, ADDR, abi_source=MagicMock(), abi_cache=abi_cache,
            start_worker=started, token_info=lambda c, a: None,
            icon_cache=None, native_price_usd=None, known_addresses=[ADDR],
        )
        qtbot.addWidget(dlg)
        return dlg

    def _sign(self, qtbot, started, *, to_addr="0x" + "22" * 20,
              data="0xa9059cbb"):
        from unittest.mock import MagicMock
        from qeth.plugins.transactions import SignTransactionDialog
        from qeth.signing import SigningRequest
        abi_cache = MagicMock()
        abi_cache.load.return_value = None
        req = SigningRequest(chain_id=1, from_addr=ADDR, to_addr=to_addr,
                             value_wei=0, data=data)
        dlg = SignTransactionDialog(
            req, ETH, abi_source=MagicMock(), abi_cache=abi_cache,
            start_worker=started, token_info=lambda c, a: None,
            icon_cache=None, native_price_usd=None, known_addresses=[ADDR],
        )
        qtbot.addWidget(dlg)
        return dlg

    _USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"

    def _approve_dlg(self, qtbot, *, amount, decimals=6, symbol="USDC"):
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        import qeth.plugins.transactions as txmod
        from qeth.plugins.transactions import SignTransactionDialog
        from qeth.signing import SigningRequest
        spender = "0x" + "11" * 20
        abi_cache = MagicMock(); abi_cache.load.return_value = None

        def tinfo(c, a):
            # decimals=None models an off-list token: no entry at all.
            if a and a.lower() == self._USDC and decimals is not None:
                return SimpleNamespace(symbol=symbol, decimals=decimals,
                                       logo_uri=None)
            return None
        req = SigningRequest(chain_id=1, from_addr=ADDR, to_addr=self._USDC,
                             value_wei=0, data=txmod._encode_approve(spender, amount))
        dlg = SignTransactionDialog(
            req, ETH, abi_source=MagicMock(), abi_cache=abi_cache,
            start_worker=lambda w: None, token_info=tinfo,
            known_addresses=[ADDR])
        qtbot.addWidget(dlg)
        return dlg, req, spender

    def test_approve_editor_prefills_unlimited(self, qtbot):
        dlg, req, _ = self._approve_dlg(qtbot, amount=(1 << 256) - 1)
        assert dlg._approve_spender is not None            # editor present
        assert dlg._allow_unlimited.isChecked()            # infinite → ticked
        assert dlg._allow_edit.isEnabled()                 # never disabled
        assert dlg._allow_edit.text() == ""                # empty…
        assert dlg._allow_edit.placeholderText() == "∞"    # …with a grey ∞

    def test_approve_dialog_shows_a_spender_identity_row(self, qtbot):
        # The Contract: row identifies the TOKEN; an approve also gets a
        # distinct Spender: row for the party the allowance empowers.
        from PySide6.QtWidgets import QLabel
        dlg, _, _ = self._approve_dlg(qtbot, amount=(1 << 256) - 1)
        labels = {lbl.text() for lbl in dlg.findChildren(QLabel)}
        assert "Spender:" in labels and "Contract:" in labels

    def test_non_approve_sign_has_no_spender_row(self, qtbot):
        from PySide6.QtWidgets import QLabel
        dlg = self._sign(qtbot, lambda w: None, data="0x")     # plain call, not approve
        labels = {lbl.text() for lbl in dlg.findChildren(QLabel)}
        assert "Spender:" not in labels

    def test_approve_typing_unticks_unlimited(self, qtbot):
        import qeth.plugins.transactions as txmod
        dlg, req, _ = self._approve_dlg(qtbot, amount=(1 << 256) - 1)
        assert dlg._allow_unlimited.isChecked()
        # Simulate the user typing into the field (textEdited fires per key).
        dlg._allow_edit.setText("42")
        dlg._on_allowance_edited("42")
        assert not dlg._allow_unlimited.isChecked()        # typing → unticked
        _, amt = txmod._parse_approve(req.data)
        assert amt == 42_000_000                           # 42 USDC @ 6dp

    def test_approve_editor_prefills_specific_amount(self, qtbot):
        dlg, req, _ = self._approve_dlg(qtbot, amount=250_000_000)  # 250 @ 6dp
        assert not dlg._allow_unlimited.isChecked()
        assert dlg._allow_edit.text() == "250"

    def test_approve_edit_reencodes_calldata_live(self, qtbot):
        import qeth.plugins.transactions as txmod
        dlg, req, spender = self._approve_dlg(qtbot, amount=(1 << 256) - 1)
        dlg._allow_unlimited.setChecked(False)
        dlg._allow_edit.setText("500")
        dlg._on_allowance_edited("500")
        sp, amt = txmod._parse_approve(req.data)
        assert amt == 500_000_000                          # 500 USDC @ 6 decimals
        assert sp.lower() == spender.lower()               # spender preserved
        assert dlg._allowance_valid

    def test_approve_unlimited_toggle_sets_max(self, qtbot):
        import qeth.plugins.transactions as txmod
        dlg, req, _ = self._approve_dlg(qtbot, amount=250_000_000)
        dlg._allow_unlimited.setChecked(True)              # → unlimited
        _, amt = txmod._parse_approve(req.data)
        assert amt == (1 << 256) - 1
        assert dlg._allow_edit.text() == ""                # stale value cleared
        assert dlg._allow_edit.placeholderText() == "∞"    # ∞ example shown

    def test_approve_invalid_amount_blocks_confirm(self, qtbot):
        dlg, req, _ = self._approve_dlg(qtbot, amount=250_000_000)
        dlg._allow_edit.setText("not a number")
        dlg._on_allowance_edited("not a number")
        assert not dlg._allowance_valid
        assert not dlg._inputs_valid()

    def test_approve_unknown_decimals_edits_raw_units(self, qtbot):
        """Off-list token (decimals unknown) → edit the raw uint256 directly
        rather than guess 18 decimals and mis-scale the allowance."""
        import qeth.plugins.transactions as txmod
        dlg, req, _ = self._approve_dlg(qtbot, amount=250_000_000, decimals=None)
        assert dlg._approve_decimals == 0
        assert dlg._allow_edit.text() == "250000000"     # raw, shown verbatim
        dlg._allow_edit.setText("777")
        dlg._on_allowance_edited("777")
        _, amt = txmod._parse_approve(req.data)
        assert amt == 777                                # raw, not ×10**18

    def test_non_approve_request_has_no_allowance_editor(self, qtbot):
        started = self._started()[1]
        dlg = self._sign(qtbot, started, data="0xa9059cbb" + "00" * 64)
        assert dlg._approve_spender is None
        assert dlg._allow_edit is None

    def test_value_total_in_summary_with_usd_not_wei(self, qtbot):
        # Value + Total sit in the fee summary (next to Expected fee), read
        # like the fee line — "X ETH (≈$Y)", never a raw "(… wei)" — and hide
        # entirely for a value-0 call.
        from decimal import Decimal
        from unittest.mock import MagicMock
        from qeth.plugins.transactions import (
            SignTransactionDialog, _native_value_with_usd)
        from qeth.signing import SigningRequest

        assert _native_value_with_usd(15 * 10 ** 17, "ETH", Decimal("3000")) \
            == "1.5 ETH  (4500.00 USD)"
        assert _native_value_with_usd(10 ** 18, "ETH", None) == "1 ETH"

        def _dlg(value_wei, data):
            abi_cache = MagicMock(); abi_cache.load.return_value = None
            req = SigningRequest(chain_id=1, from_addr=ADDR,
                                 to_addr="0x" + "22" * 20,
                                 value_wei=value_wei, data=data)
            d = SignTransactionDialog(
                req, ETH, abi_source=MagicMock(), abi_cache=abi_cache,
                start_worker=lambda w: None, native_price_usd=Decimal("3000"))
            qtbot.addWidget(d)
            d.show()
            return d

        # value > 0 → Value + Total revealed once the fee lands, with USD.
        d1 = _dlg(15 * 10 ** 17, "0x")
        d1._update_extra_totals(int(21000 * 30e9))
        assert d1._summary_form.isRowVisible(d1._value_row_lbl)
        assert d1._value_row_lbl.text() == "1.5 ETH  (4500.00 USD)"
        assert "1.5006" in d1._total_row_lbl.text()      # value + fee
        assert "wei)" not in d1._value_row_lbl.text()

        # value == 0 → neither row shown.
        d0 = _dlg(0, "0xa9059cbb")
        d0._update_extra_totals(int(21000 * 30e9))
        assert not d0._summary_form.isRowVisible(d0._value_row_lbl)
        assert not d0._summary_form.isRowVisible(d0._total_row_lbl)

    def test_replace_mode_locks_nonce_and_floors_fees(self, qtbot, tmp_qeth):
        """Speed up / cancel re-uses SignTransactionDialog in replace mode:
        the nonce is locked to the pending tx's and the suggested fees are
        clamped UP to the bump floor (even when the network has since
        dipped below it)."""
        from unittest.mock import MagicMock
        from qeth.plugins.transactions import SignTransactionDialog
        from qeth.signing import ReplacementFloor, SigningRequest
        _, started = self._started()
        floor = ReplacementFloor(max_fee_per_gas=60_000_000_000,
                                 max_priority_fee_per_gas=3_000_000_000)
        req = SigningRequest(chain_id=1, from_addr=ADDR, to_addr="0x" + "22" * 20,
                             value_wei=0, data="0x", nonce=7,
                             max_fee_per_gas=60_000_000_000,
                             max_priority_fee_per_gas=3_000_000_000)
        abi_cache = MagicMock()
        abi_cache.load.return_value = None
        dlg = SignTransactionDialog(
            req, ETH, abi_source=MagicMock(), abi_cache=abi_cache,
            start_worker=started, token_info=lambda c, a: None,
            icon_cache=None, native_price_usd=None, known_addresses=[ADDR],
            fixed_nonce=7, fee_floor=floor,
            replace_label="Speed Up Transaction",
        )
        qtbot.addWidget(dlg)
        assert dlg.windowTitle() == "Speed Up Transaction"
        # Network suggestion comes back BELOW the floor + a different nonce.
        dlg._on_gas_suggested({
            "base_fee": 20_000_000_000, "estimated_gas": 21000, "gas": 21000,
            "max_fee_per_gas": 25_000_000_000,
            "max_priority_fee_per_gas": 1_000_000_000,
            "nonce": 99,
        })
        assert dlg.spin_max_fee.value() == 60.0      # clamped up to floor (gwei)
        assert dlg.spin_priority.value() == 3.0
        fin = dlg.finalised_request()
        assert fin.nonce == 7                        # fixed, not the suggested 99
        assert fin.max_fee_per_gas == 60_000_000_000

    def test_expected_fee_field_grows_for_async_value(self, qtbot, tmp_qeth):
        """The Expected-fee value arrives async, after the field was already
        sized to its "—" placeholder. macOS QFormLayout defaults to
        FieldsStayAtSizeHint + AlignHCenter, so the word-wrapping fee wrapped
        into that tiny field and rendered as a bare, centered "≈". Pin the
        growing + left-aligned behaviour so the estimate shows everywhere."""
        import os

        from PySide6.QtCore import Qt
        from PySide6.QtGui import QGuiApplication
        from PySide6.QtWidgets import QFormLayout
        _, started = self._started()
        dlg = self._sign(qtbot, started)
        if os.environ.get("QT_QPA_PLATFORM") == "cocoa":
            assert QGuiApplication.platformName() == "cocoa"
        dlg.show()
        qtbot.waitExposed(dlg)
        assert dlg.max_total_lbl.text() == "—"

        dlg._on_gas_suggested({
            "base_fee": 20_000_000_000, "estimated_gas": 21000, "gas": 21000,
            "max_fee_per_gas": 25_000_000_000,
            "max_priority_fee_per_gas": 1_000_000_000, "nonce": 1,
        })
        fee = dlg.max_total_lbl.text()
        assert fee.startswith("≈") and "ETH" in fee \
            and any(c.isdigit() for c in fee), fee   # a real value, not a bare "≈"

        label = dlg.max_total_lbl
        assert label.isVisible()
        qtbot.waitUntil(
            lambda: label.contentsRect().width() >= label.fontMetrics().horizontalAdvance(fee)
        )

        def _form_of(target):
            for form in dlg.findChildren(QFormLayout):
                for r in range(form.rowCount()):
                    it = form.itemAt(r, QFormLayout.ItemRole.FieldRole)
                    if it is not None and it.widget() is target:
                        return form
            return None

        form = _form_of(dlg.max_total_lbl)
        assert form is not None
        assert (form.fieldGrowthPolicy()
                == QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        assert bool(form.formAlignment() & Qt.AlignmentFlag.AlignLeft)

    def test_nonce_reresolved_at_signing_time(self, qtbot, tmp_qeth):
        """Two composer dialogs for one account can be open at once (a dapp
        sign alongside a GUI Send). Each captured its nonce at open; the
        second to Confirm must re-resolve against the floor so it doesn't
        reuse — and replace — the first's tx. Regression for the same-nonce
        collision."""
        from unittest.mock import MagicMock
        from qeth.plugins.transactions import SignTransactionDialog
        from qeth.signing import SigningRequest
        _, started = self._started()
        # Mutable floor: None at open (nothing in flight), then a sibling tx
        # broadcasts and the floor jumps past the captured nonce.
        floor = {"v": None}
        req = SigningRequest(chain_id=1, from_addr=ADDR, to_addr="0x" + "22" * 20,
                             value_wei=0, data="0x")
        abi_cache = MagicMock(); abi_cache.load.return_value = None
        dlg = SignTransactionDialog(
            req, ETH, abi_source=MagicMock(), abi_cache=abi_cache,
            start_worker=started, token_info=lambda c, a: None,
            icon_cache=None, native_price_usd=None, known_addresses=[ADDR],
            nonce_floor_provider=lambda cid, a: floor["v"],
        )
        qtbot.addWidget(dlg)
        # Gas came back with the mined-count nonce 5 (no floor at open).
        dlg._on_gas_suggested({
            "base_fee": 20_000_000_000, "estimated_gas": 21000, "gas": 21000,
            "max_fee_per_gas": 25_000_000_000,
            "max_priority_fee_per_gas": 1_000_000_000, "nonce": 5,
        })
        assert dlg.finalised_request().nonce == 5    # nothing in flight yet
        # A sibling composer confirms nonce 5 → floor is now 6.
        floor["v"] = 6
        assert dlg.finalised_request().nonce == 6    # bumped, no collision
        # A stale/lower floor never drags the nonce back down.
        floor["v"] = 3
        assert dlg.finalised_request().nonce == 5

    def test_fixed_nonce_never_bumped_by_floor(self, qtbot, tmp_qeth):
        """Replace mode pins the nonce (speed-up / cancel targets a specific
        pending tx); the floor must not bump it even when a provider is
        wired and reports a higher value."""
        from unittest.mock import MagicMock
        from qeth.plugins.transactions import SignTransactionDialog
        from qeth.signing import ReplacementFloor, SigningRequest
        _, started = self._started()
        floor = ReplacementFloor(max_fee_per_gas=60_000_000_000,
                                 max_priority_fee_per_gas=3_000_000_000)
        req = SigningRequest(chain_id=1, from_addr=ADDR, to_addr="0x" + "22" * 20,
                             value_wei=0, data="0x", nonce=7,
                             max_fee_per_gas=60_000_000_000,
                             max_priority_fee_per_gas=3_000_000_000)
        abi_cache = MagicMock(); abi_cache.load.return_value = None
        dlg = SignTransactionDialog(
            req, ETH, abi_source=MagicMock(), abi_cache=abi_cache,
            start_worker=started, token_info=lambda c, a: None,
            icon_cache=None, native_price_usd=None, known_addresses=[ADDR],
            fixed_nonce=7, fee_floor=floor, replace_label="Speed Up Transaction",
            nonce_floor_provider=lambda cid, a: 99,   # would bump if not pinned
        )
        qtbot.addWidget(dlg)
        dlg._on_gas_suggested({
            "base_fee": 20_000_000_000, "estimated_gas": 21000, "gas": 21000,
            "max_fee_per_gas": 25_000_000_000,
            "max_priority_fee_per_gas": 1_000_000_000, "nonce": 99,
        })
        assert dlg.finalised_request().nonce == 7    # pinned, not 99

    def test_reject_blocked_while_signing(self, qtbot, tmp_qeth):
        """Esc / window-close must not reject the dialog while a sign worker is
        running — the signing continues on the device and the tx broadcasts,
        so emitting `rejected` (→ dapp 'User cancelled') would be a lie. It
        re-enables on failure so the user can then genuinely cancel.
        Regression for 1e."""
        from PySide6.QtGui import QCloseEvent
        _, started = self._started()
        dlg = self._sign(qtbot, started)
        rejected: list = []
        dlg.rejected.connect(lambda: rejected.append(True))

        dlg.set_signing_in_progress(True)
        dlg.reject()                       # Esc mid-signing
        assert rejected == []              # swallowed
        ev = QCloseEvent()
        dlg.closeEvent(ev)                 # WM close mid-signing
        assert not ev.isAccepted()         # refused

        dlg.set_signing_in_progress(False)   # signing failed → re-enabled
        dlg.reject()                       # user genuinely cancels now
        assert rejected == [True]

    def test_stale_gas_estimate_dropped(self, qtbot, tmp_qeth):
        """A recipient edit re-kicks GasSuggestionWorker; the workers finish out
        of order, so only the LATEST one's result may land (a stale estimate is
        for the wrong recipient — ERC-20 transfer gas differs, cold vs warm
        slot). Dropped by emitting-worker identity. Regression for 5d."""
        from unittest.mock import MagicMock
        from qeth.plugins.transactions import GasSuggestionWorker
        _, started = self._started()
        dlg = self._sign(qtbot, started)
        info = {"base_fee": 1, "estimated_gas": 21000, "gas": 21000,
                "max_fee_per_gas": 2, "max_priority_fee_per_gas": 1, "nonce": 0}
        cur = dlg._gas_worker              # the worker kicked on construction
        assert cur is not None
        # A stale (superseded) worker emits late — must be dropped.
        stale = GasSuggestionWorker(dlg.chain, MagicMock())
        stale.suggested.connect(dlg._on_gas_suggested)
        stale.suggested.emit({**info, "gas": 99999})
        assert not dlg._gas_ready          # dropped — nothing applied
        # The latest worker's result applies.
        cur.suggested.emit({**info, "gas": 50000})
        assert dlg._gas_ready
        assert dlg.spin_gas.value() == 50000

    def test_gnosis_tiny_tip_survives_the_spinbox(self, qtbot, tmp_qeth):
        """Gnosis idle: base fee ~610 kwei → suggested tip ~30 kwei =
        0.000030528 gwei, below the spinbox's default 4 decimals.
        QDoubleSpinBox rounds the STORED value, so without widening the
        precision the tip quantizes to 0.0 and the tx is signed with a
        0-wei tip Gnosis rejects ("FeeTooLow … 0 < 1") — silently
        undoing apply_gas_policy's floor."""
        _, started = self._started()
        dlg = self._sign(qtbot, started)
        dlg._on_gas_suggested({
            "base_fee": 610_575, "estimated_gas": 21_000, "gas": 21_000,
            "max_fee_per_gas": 1_221_150,         # 2 × base
            "max_priority_fee_per_gas": 30_528,   # 5 % of base
            "nonce": 0,
        })
        fin = dlg.finalised_request()
        assert fin.max_priority_fee_per_gas == 30_528
        assert fin.max_fee_per_gas == 1_221_150

    def test_one_wei_tip_floor_survives_the_spinbox(self, qtbot, tmp_qeth):
        """The 1-wei policy floor (fully idle Gnosis) needs the full
        9 decimals to round-trip."""
        _, started = self._started()
        dlg = self._sign(qtbot, started)
        dlg._on_gas_suggested({
            "base_fee": 18, "estimated_gas": 21_000, "gas": 21_000,
            "max_fee_per_gas": 36, "max_priority_fee_per_gas": 1,
            "nonce": 0,
        })
        assert dlg.finalised_request().max_priority_fee_per_gas == 1

    def test_both_dialogs_have_an_events_tab(self, qtbot, tmp_qeth):
        _, started = self._started()
        for dlg in (self._send(qtbot, started), self._sign(qtbot, started)):
            assert [dlg._tabs.tabText(i) for i in range(dlg._tabs.count())] \
                == ["&Details", "&Events"]

    def test_simulation_note_shows_as_placeholder(self, qtbot, tmp_qeth):
        """A SimulationNote outcome (e.g. calldata to a code-less TAC
        system contract) must surface its text — not render as an empty
        events list implying 'this tx does nothing'."""
        from qeth.plugins.transactions.simulate import SimulationNote
        _, started = self._started()
        dlg = self._send(qtbot, started)
        dlg._sim_key = ("k",)
        dlg._sim_done = False
        dlg._on_sim_ready(("k",), SimulationNote("(target has no code…)"))
        assert "no code" in dlg._events.events_view.toPlainText()

    def test_busy_spinner_animates_then_stops(self, qtbot, tmp_qeth):
        """set_busy shows an animated spinner; a result/placeholder stops
        the timer so it can't tick into a settled pane."""
        _, started = self._started()
        ev = self._send(qtbot, started)._events
        ev.set_busy("simulating…")
        assert ev._spin_timer.isActive()
        first = ev.events_view.toPlainText()
        assert "simulating…" in first
        ev._tick_spinner()                       # advance one frame
        assert ev.events_view.toPlainText() != first   # the glyph moved
        assert "simulating…" in ev.events_view.toPlainText()
        ev.set_logs([])                          # result arrives
        assert not ev._spin_timer.isActive()
        ev.set_busy("again…")
        ev.set_placeholder("(done)")             # or a placeholder
        assert not ev._spin_timer.isActive()

    def test_verified_badge_tracks_result_type(self, qtbot, tmp_qeth):
        """VerifiedLogs (Helios-backed simulation) shows the ⚡ verified
        badge; a plain unverified result hides it again; placeholders
        (new sim starting, failures) clear it."""
        from qeth.plugins.transactions.simulate import VerifiedLogs
        _, started = self._started()
        dlg = self._send(qtbot, started)
        ev = dlg._events
        assert ev.verified_lbl.isHidden()              # default: off
        dlg._sim_key, dlg._sim_done = ("k",), False
        dlg._on_sim_ready(("k",), VerifiedLogs([]))
        assert not ev.verified_lbl.isHidden()          # verified → badge
        dlg._sim_key, dlg._sim_done = ("k2",), False
        dlg._on_sim_ready(("k2",), [])                 # plain unverified
        assert ev.verified_lbl.isHidden()
        dlg._sim_key, dlg._sim_done = ("k3",), False
        dlg._on_sim_ready(("k3",), VerifiedLogs([]))
        ev.set_placeholder("(simulating…)")            # new sim starting
        assert ev.verified_lbl.isHidden()

    def test_send_blocked_until_inputs_valid(self, qtbot, tmp_qeth, monkeypatch):
        import qeth.plugins.transactions.simulate as sim
        monkeypatch.setattr(sim, "fork_available", lambda: True)
        workers, started = self._started()
        dlg = self._send(qtbot, started)
        dlg._maybe_simulate()                 # no recipient/amount yet
        assert "valid recipient" in dlg._events.events_view.toPlainText()
        assert not workers                    # nothing simulated

    def test_send_simulates_and_caches_until_inputs_change(
            self, qtbot, tmp_qeth, monkeypatch):
        import qeth.plugins.transactions.simulate as sim
        from qeth.plugins.transactions import SimulateWorker
        monkeypatch.setattr(sim, "fork_available", lambda: True)
        workers, started = self._started()
        dlg = self._send(qtbot, started)
        dlg.recipient_edit.setText("0x" + "bb" * 20)
        dlg.amount_edit.setText("5")
        dlg._maybe_simulate()
        assert len(workers) == 1 and isinstance(workers[0], SimulateWorker)
        dlg._maybe_simulate()                 # re-open, unchanged → cached
        assert len(workers) == 1
        dlg.amount_edit.setText("6")          # params change → re-simulate
        dlg._maybe_simulate()
        assert len(workers) == 2

    def test_send_ready_renders_simulated_transfer(self, qtbot, tmp_qeth):
        from qeth.abi import _TRANSFER_TOPIC
        _, started = self._started()
        dlg = self._send(qtbot, started)
        def ta(a): return "0x" + "00" * 12 + a[2:]
        usdc = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
        logs = [{"address": usdc,
                 "topics": [_TRANSFER_TOPIC, ta(ADDR), ta("0x" + "bb" * 20)],
                 "data": "0x" + f"{100:064x}"}]
        dlg._sim_key = ("k",)                 # pretend this sim is active
        dlg._sim_done = False                  # …and in flight
        dlg._on_sim_ready(("k",), logs)
        text = dlg._events.events_view.toPlainText()
        assert "Transfer(" in text
        assert ADDR.lower() in text.lower()   # our wallet (sender) shown

    def test_sim_ready_ignores_stale_result(self, qtbot, tmp_qeth):
        _, started = self._started()
        dlg = self._send(qtbot, started)
        dlg._events.set_placeholder("(simulating…)")
        dlg._sim_key = ("current",)
        dlg._on_sim_ready(("old",), [])       # superseded → ignored
        assert "simulating" in dlg._events.events_view.toPlainText()

    def test_revert_shows_red_banner_and_events_note(
            self, qtbot, tmp_qeth, monkeypatch):
        from qeth.plugins.transactions.simulate import RevertNote
        _, started = self._started()
        dlg = self._send(qtbot, started)
        dlg._sim_key = ("k",)
        dlg._sim_done = False
        dlg._on_sim_ready(("k",), RevertNote("ERC20: insufficient allowance"))
        # Prominent red warning above Confirm (isHidden, not isVisible — the
        # dialog isn't shown in the test, but the banner is explicitly shown).
        banner = dlg.revert_banner()
        assert not banner.isHidden()
        assert "revert" in banner.text().lower()
        assert "insufficient allowance" in banner.text()
        # ...mirrored in the Events tab.
        assert "reverts" in dlg._events.events_view.toPlainText()

    def test_verified_revert_is_labelled(self, qtbot, tmp_qeth):
        from qeth.plugins.transactions.simulate import RevertNote
        _, started = self._started()
        dlg = self._send(qtbot, started)
        dlg._sim_key = ("k",)
        dlg._sim_done = False
        dlg._on_sim_ready(("k",), RevertNote("boom", verified=True))
        assert "verified" in dlg.revert_banner().text().lower()

    def test_inconclusive_sim_does_not_warn_of_revert(
            self, qtbot, tmp_qeth, monkeypatch):
        # None now means 'couldn't tell' (no route / transient), NOT a revert —
        # so no red banner and no revert wording.
        import qeth.plugins.transactions.simulate as sim
        monkeypatch.setattr(sim, "fork_available", lambda: True)
        _, started = self._started()
        dlg = self._send(qtbot, started)
        dlg._sim_key = ("k",)
        dlg._sim_done = False
        dlg._on_sim_ready(("k",), None)
        assert dlg.revert_banner().isHidden()
        assert "revert" not in dlg._events.events_view.toPlainText().lower()

    def test_no_route_shows_unavailable_hint(
            self, qtbot, tmp_qeth, monkeypatch):
        # No fork engine AND this endpoint already learned to lack simulateV1
        # → neither route can run, so show the 'no simulation' note.
        import qeth.plugins.transactions.simulate as sim
        monkeypatch.setattr(sim, "fork_available", lambda: False)
        monkeypatch.setitem(sim._SIMV1_SUPPORT, ETH.rpc_url, False)
        workers, started = self._started()
        dlg = self._send(qtbot, started)
        dlg.recipient_edit.setText("0x" + "bb" * 20)
        dlg.amount_edit.setText("5")
        dlg._maybe_simulate()
        text = dlg._events.events_view.toPlainText()
        assert "eth_simulateV1" in text and "py-evm" in text
        assert not workers                    # no worker kicked

    def test_simv1_endpoint_simulates_without_fork_engine(
            self, qtbot, tmp_qeth, monkeypatch):
        # No fork engine but the endpoint's simulateV1 support is unprobed →
        # still kick the worker (it'll try the fast path).
        import qeth.plugins.transactions.simulate as sim
        from qeth.plugins.transactions import SimulateWorker
        monkeypatch.setattr(sim, "fork_available", lambda: False)
        sim._SIMV1_SUPPORT.pop(ETH.rpc_url, None)
        workers, started = self._started()
        dlg = self._send(qtbot, started)
        dlg.recipient_edit.setText("0x" + "bb" * 20)
        dlg.amount_edit.setText("5")
        dlg._maybe_simulate()
        assert len(workers) == 1 and isinstance(workers[0], SimulateWorker)

    def test_sign_simulates_fixed_request_once(
            self, qtbot, tmp_qeth, monkeypatch):
        import qeth.plugins.transactions.simulate as sim
        monkeypatch.setattr(sim, "fork_available", lambda: True)
        workers, started = self._started()
        dlg = self._sign(qtbot, started)
        dlg._maybe_simulate()
        assert len(workers) == 1
        dlg._maybe_simulate()                 # fixed tx → cached
        assert len(workers) == 1

    def test_sign_contract_creation_blocked(self, qtbot, tmp_qeth):
        _, started = self._started()
        dlg = self._sign(qtbot, started, to_addr=None, data="0x60806040")
        dlg._maybe_simulate()
        assert "contract creation" in dlg._events.events_view.toPlainText()

    def test_timeout_resolves_tab_and_ignores_late_result(
            self, qtbot, tmp_qeth, monkeypatch):
        # A slow fork (Arbitrum-style) must not spin the tab forever: the
        # timeout resolves it, and a late worker result is ignored.
        import qeth.plugins.transactions.simulate as sim
        monkeypatch.setattr(sim, "fork_available", lambda: True)
        _, started = self._started()
        dlg = self._send(qtbot, started)
        dlg.recipient_edit.setText("0x" + "bb" * 20)
        dlg.amount_edit.setText("5")
        dlg._maybe_simulate()
        assert not dlg._sim_done                 # in flight, timer running
        key = dlg._sim_key
        dlg._on_sim_timeout()
        assert dlg._sim_done
        assert "timed out" in dlg._events.events_view.toPlainText()
        # The worker eventually returns — must be ignored, not re-rendered.
        dlg._on_sim_ready(key, [{"address": "0x" + "a0" * 20,
                                 "topics": [], "data": "0x"}])
        assert "timed out" in dlg._events.events_view.toPlainText()

    def test_close_detaches_in_flight_worker(
            self, qtbot, tmp_qeth, monkeypatch):
        # The dialogs are non-modal; a worker can outlive a closed dialog.
        # Closing must disconnect it so a late `ready` can't reach the
        # (deleted) dialog.
        import qeth.plugins.transactions.simulate as sim
        monkeypatch.setattr(sim, "fork_available", lambda: True)
        _, started = self._started()
        dlg = self._send(qtbot, started)
        dlg.recipient_edit.setText("0x" + "bb" * 20)
        dlg.amount_edit.setText("5")
        dlg._maybe_simulate()
        w = dlg._sim_worker
        assert w is not None
        dlg.reject()                             # emits finished → _detach_sim
        assert dlg._sim_worker is None
        # Late emit on the detached worker is now a no-op (no slot), so the
        # placeholder is untouched and nothing raises.
        before = dlg._events.events_view.toPlainText()
        w.ready.emit([{"address": "0x" + "a0" * 20, "topics": [], "data": "0x"}])
        assert dlg._events.events_view.toPlainText() == before
