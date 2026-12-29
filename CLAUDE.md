# qeth — Claude context

Qt-based Ethereum wallet with Ledger support and a Frame-compatible
JSON-RPC server. Desktop Linux primary; targets system PySide6 so the
user's Qt theme applies.

## Layout

- `qeth/__main__.py` — entry point (`uv run python -m qeth`)
- `qeth/ui.py` — PySide6 main window, dialogs, token panel, QThread workers
- `qeth/store.py` — JSON config at `~/.qeth/config.json` (accounts, chains, default account, hidden/shown token overrides)
- `qeth/chain.py` — sync JSON-RPC client (`EthClient`) shaped like `w3.eth.*`; the seam for swapping to web3.py later
- `qeth/async_chain.py` — async transport (`AsyncWeb3` over a `WebSocketProvider` or async-http failover stack) for the live watcher; mirrors `chain.py`'s UA / failover / PoA plumbing. `ws_urls_for(chain)` resolves explicit `Chain.ws_url` → derived `https→wss`; custom RPC overrides never restore public endpoints.
- `qeth/plugins/transactions/live_watcher.py` — the WebSocket live-update watcher: a `QThread` running one asyncio loop that subscribes per active chain to `newHeads` (→ pending-tx confirmation, the async port of `PendingProbeWorker`) and the on-screen account's ERC-20 `Transfer` logs (→ live token balances). **On by default**; `QETH_LIVE_WS=0` disables it. A pure accelerator over the always-on polling floor. Design + rationale in `docs/ws-subscriptions.md`.
- `qeth/chains.py` — `Chain` dataclass (incl. `ws_url` for the live watcher; `family` `"evm"`/`"tron"`, `native_decimals`, `api_url`/`api_fallbacks` for a family's own HTTP API, `multicall_address` when Multicall3 isn't at the canonical address) + `DEFAULT_CHAINS` (Ethereum, OP, Polygon, Arb, Base, Gnosis, BSC, Robinhood on DRPC/publicnode, and Tron)
- `qeth/address.py` — per-family address codecs: `codec_for(chain).parse(text)` → internal `0x` hex, `.display(addr)` → EIP-55 or Tron `T…` (base58check); `parse_any` picks the family from the text. `qeth/explorer.py` — `explorer_url(chain, kind, value)`, Etherscan-family paths or Tronscan's `#/` routes.
- `qeth/tron/` — Tron (docs/tron.md): `tx.py` (proto3 encoding of `Transaction.raw` — Transfer / TriggerSmartContract — built LOCALLY, never a node's txID; txid = sha256(raw_data); TaPoS `ref_block`; signature helpers), `client.py` (`TronClient` over the full-node HTTP API — PublicNode first, TronGrid fallback since keyless TronGrid is ~3 req/s — plus TronGrid's indexed `/v1` via `index_get`), `fees.py` (bandwidth / activation / energy burn estimate, `fee_limit`, `build_tx` with a fresh solid-block reference expiring 10 min after head), `history.py` (`TronGridTransactionSource`), `paths.py` (coin type 195 schemes), ABIs from the chain itself (`abi.TronAbiSource`: `wallet/getcontract`'s deployed ABI, normalised, proxy-resolved; the transactions plugin routes Tron chain ids to it), `messages.py` (TronWeb's message digests — TIP-191 `signMessageV2`, the legacy fixed-`\n32`-header `trx.sign(hex)` — and a port of TronWeb's TIP-712 encoder: `trcToken` keeps its name in the type hash, addresses in any form; `check_domain_chain` refuses a domain not pinning the Tron chain, since the same key's signature would be valid EIP-712 for its EVM account). Send on Tron is the SAME composer as EVM: `plugins/transactions/tron_send._TronFeesMixin` swaps `_TxComposerDialog`'s fee hooks (`_build_gas_section` / `_kick_gas` / `_update_max_total` / `_set_fee_controls_enabled` / `_native_fee_reserve`, `finalised_tron` instead of `finalised_request`) → `TronSendTokenDialog(_TronFeesMixin, SendTokenDialog)`; events come from the node's own simulation (`simulate._simulate_tron`), recipient identity from Tronscan (`contract_identity.TronIdentitySource`, which `ContractIdentitySource` delegates Tron chains to). Tron reads (TRX balance, TRC-20 multicall, metadata) go through the unchanged `EthClient` over Tron's read-only `/jsonrpc`; sending never does.
- `qeth/ledger.py` — Ledger signing + account discovery on qeth's own client (`ledger_app.py`). Driven from QThread workers, but **all** device calls route through `ledger_hid.py` (never touch HID from a worker directly — see the thread-safety convention below). Every signature's y-parity is recovered against the account being signed for (`ledger_app.recover_parity`) — the device's `v` byte is never trusted, and a signature that doesn't recover to the account is refused. With several Ledgers plugged in, signing uses the one deriving the account (`_on_device_holding`, skipping a locked one); discovery refuses to guess.
- `qeth/ledger_app.py` — qeth's Ledger Ethereum-app client (Qt-free; replaced ledgereth — plan + milestones in `docs/ledger-clear-signing.md`). Ledger's USB-HID framing straight on `hidapi` (channel/tag/sequence-checked reassembly, a continuation timeout, no `assert`-based validation), a Speculos TCP transport (`QETH_LEDGER_SPECULOS=host:port` points qeth itself at an emulator), `EthApp` (GET CONFIGURATION / GET ADDRESS / SIGN tx / personal sign / EIP-712 by hashes), the status-word → sentence table, and device model from the USB product id. Encodings are pinned byte-for-byte to what ledgereth sent by golden vectors (`tests/data/ledger_golden_apdus.json`); `tests/test_ledger_app.py`'s `SoftLedger` signs with real keys like the device (incl. the low-byte EIP-155 `v`).
- `qeth/ledger_metadata.py` — the local mirror of Ledger's signed ERC-20 token descriptors (M4 of `docs/ledger-clear-signing.md`): the WHOLE token list for every EVM chain in the store, from Ledger's keyless CAL, ETag-revalidated (an unchanged dataset = one 304), refreshed by `plugins/wallets/ledger_mirror.py`'s hourly scheduler while a Ledger account exists — **never because of a signature**, so the lookup at signing time tells no server what's being signed. `TokenMirror.lookup` verifies Ledger's signature on the host (sha256 + the legacy key from app-ethereum `doc/apdu.md`) before `LedgerSigner` sends `PROVIDE ERC 20 TOKEN INFORMATION`; the signing spinner says what the device will show (`SignerPlugin.tx_progress_text`). Don't add an online fallback for a token missing from the mirror — that's exactly the leak the design avoids. Also holds `Eip712FilterSet` (M5b): Ledger's signed EIP-712 filters from the shipped, FROZEN snapshot `qeth/data/ledger_eip712_filters.json` (npm `@ledgerhq/cryptoassets-evm-signatures@13.7.1`'s `eip712_v2.json`, byte-for-byte, sha256 pinned by a test; provenance + license beside it — Ledger removed the source file and its live `/dapps` is per-message and partner-gated), keyed `chainId:verifyingContract:schemaHash`, each entry's signatures checked on first lookup (same legacy key).
- `qeth/ledger_eip712.py` — EIP-712 typed data as the Ledger app's full-message commands (M5 of `docs/ledger-clear-signing.md`; Qt-free): `parse_typed_data` normalises the dapp's JSON the way eth_account reads it (domain fields in eth_account's own order, its readings of bools/hex ints/bytes) into a schema + leaf-encoded value tree, and `v1_commands` (app 1.9.19+, streaming review: domain fields then the message hash) / `v2_commands` (app 1.24+, two TLV payloads checked before the review, every field shown) build the wire from it; what the device can't carry raises `Eip712Unsupported` → the hashes (V0). `LedgerSigner.sign_typed_data` picks by app version and falls back to V0 when the app refuses before showing anything (the Nano S answers `0x6D00`). Pinned byte-for-byte to Ledger's reference client (`tests/data/ledger_eip712_golden.json`) and by re-hashing against eth_account. **Filters (M5b)**: a message in the snapshot (`schema_hash` = sha224 of the types JSON, structs sorted by name — what the device computes from the definitions it gets) goes first as `filtered_v1_commands` (app 1.12+; V1-only, definitions sorted by name, token info from the M4 mirror, each filter right before its value, empty arrays' filters "discarded") → Ledger's labels, no blind signing; `check_filters` refuses any filter that doesn't lead to a value it can format, and a device refusal before SIGN sends the message undescribed. Pinned to the reference client too (`tests/data/ledger_eip712_filter_golden.json`).
- `qeth/eip712_values.py` — eth_account's reading of EIP-712 values (`read_int` / `read_bytes` / `read_bool` / `read_address`, `DOMAIN_FIELDS` in eth_account's order, `Eip712Unsupported`), shared by the Ledger encoder and the Trezor normaliser so what each device hashes matches qeth's hash. `signing.typed_data_hashes` is eth_account's domain / message hash both signers recover against.
- `qeth/trezor_definitions.py` — the local copy of Trezor's signed definitions (`docs/trezor-clear-signing.md`; Qt-free): the WHOLE `data.trezor.io/firmware/definitions/definitions.tar.xz` (~14 MB: networks, tokens, ERC-7730 display formats), revalidated by ETag (unchanged = one 304), its Ethereum part split by chain id mod 32 into xz tar buckets under `~/.qeth/trezor/definitions/` (xz shares the Merkle proofs: ~16 MB vs ~46 MB as a zip); refreshed by `plugins/wallets/trezor_mirror.py` while a Trezor account exists (shared `mirror_scheduler.MirrorScheduler` with the Ledger mirror). `lookup` verifies each definition on the host against Trezor's production keys (`verify_definition`) — the firmware aborts the whole signature on a bad one. No online fallback.
- `qeth/device_thread.py` — `DeviceJobService`: the generic one-process-lifetime-thread job queue a USB hardware wallet runs on (callers block on a `Future`; optional `after_job` hook). `ledger_hid.LedgerHidService` and the Trezor service are instances.
- `qeth/trezor.py` — Trezor signing + discovery via **trezorlib** (the optional `trezor` extra, imported lazily; missing → "install qeth[trezor]"). Every call is a job on the Trezor device thread (`run_trezor_job(fn(session), ui)`), which also **caches the trezorlib session** (so a passphrase wallet isn't re-asked per signature; the USB transport is still opened per call, so Suite can use the device between jobs) and rebuilds it once on a stale transport / `InvalidSessionError`. **Passphrase wallets:** the session IS one passphrase wallet, so it's ENDED (`_Connection.forget`) when the holds-check fails (a typo'd passphrase otherwise refused every retry until a re-plug) and at the start of every `TrezorWorker` scan (`fresh_session`), so the next job asks for the passphrase again. `TrezorSigner` (EIP-1559 + legacy tx, personal_sign, EIP-712 — full `sign_typed_data`, hash-only on a Trezor One) checks the device holds the address first, like Ledger; EIP-712 goes as `trezor_typed_data(typed)` — values read the way eth_account reads them (`eip712_values`) and put in the forms trezorlib encodes (it refused hex amounts / "true" MIDWAY through the review), domain type rebuilt in eth_account's order; an array of arrays (no firmware support, and core firmware has NO hash-signing message — `UnexpectedMessage`) is refused before the device shows anything; every typed signature is recovered against eth_account's hash (`v` from recovery); raw txs are assembled by `signing.signed_eip1559_tx` / `signed_legacy_tx` (shared with the QR signer). Tx signing answers the firmware's mid-signature definition requests (chain / token / ERC-7730 display format) from the LOCAL copy of Trezor's archive (`trezor_definitions`) — never data.trezor.io per signature; if the firmware refuses a definition qeth sent (`_refused_definitions`: a DataError about a definition, e.g. older than its minimum date) the tx is signed again without any (raw display) rather than failing (`_sign_with_definitions`). Device callbacks (PIN / passphrase / THP pairing code / "confirm on device") reach the job's `SignerInteraction`. `TrezorWorker` discovery: BIP44 / Legacy export ONE public node and derive on the host (`qr.derive`); Ledger Live asks per address; emits the wallet's root `fingerprint` (per seed AND passphrase) stored as the account's `xfp` to key its device tree. trezorlib's `@workflow` ParamSpec typing reads every `ethereum.*` parameter as `Never` under mypy, hence the `_ethereum() -> Any` accessor.
- `qeth/ledger_hid.py` — single-thread Ledger/HID execution service. Funnels every device call (discovery, signing, the availability probe) through one process-lifetime thread via `run_ledger_hid_job()`; each job opens and closes the device (`ledger_app.connect`), so no handle outlives it. hidapi's macOS backend ties the HID handle to the thread that opened it, so this is load-bearing on macOS.
- `qeth/token_discovery/` — every way tokens are found: `sources.py` (per-holder explorer sources: Etherscan v2 / Blockscout + the `BLOCKSCOUT_INSTANCES` / `ETHERSCAN_V2_*` endpoint maps reused across the codebase; `TokenSource` ABC), `tokenlists.py` (curated whitelists from Uniswap / CoinGecko / Curve / 1inch, merged + disk-cached at `~/.qeth/tokenlists/`), `toptokens.py` (top-by-market-cap head), `own_history.py` (`discover_own_tokens` — vault/LP tokens the user obtained via their OWN txs, reconstructed from the tx + activity caches — DISK only, so it misses a deposit whose tx was never loaded into the Transactions tab), `vault_provenance.py` (the network rescue for exactly that miss: `read_vault_assets` is a cheap `asset()`-multicall pre-filter narrowing held-but-unrecognised tokens to the rare ERC-4626-shaped ones, then `self_acquired_via_own_tx` confirms **provenance** — the account acquired it via a tx it SENT, not an airdrop — from explorer `Transfer(*, to=owner)` logs; that's a stronger "not spam" signal than any redeem simulation, and needs none). Public API re-exported from the package `__init__`. (The Transfer/Approval log fetches use the **explorer logs API**, not node `eth_getLogs` — public RPCs cap the block range and reject a full-history query.)
- `qeth/pricing/` — USD price discovery: `base.py` (`Price` / `PriceSource`), `native.py` (native-asset CoinGecko id), `defillama.py` (the free keyless primary source), `onchain.py` (on-chain vault/LP pricing — ERC-4626, Curve LP, UniV2 LP — via `EthClient` multicall, with `ChainedPriceSource` falling back to it when DefiLlama has no quote).
- `qeth/plugins/transactions/contract_identity.py` — "what is this contract": name/verified (Etherscan v2 `getsourcecode`) + deployer/date (`getcontractcreation`) + public name-tags for the address and its deployer (Blockscout OLI metadata service — free; "AladdinDAO: Deployer", "Binance: Hot Wallet"). `fetch_labels` folds the tag's `meta.projectName` into a bare `name` (`_tag_label`: Curve's "Router v1.2" + project "Curve Finance" → "Curve Finance: Router v1.2") so every OLI label reads "Project: Name", without double-prefixing an already-`Project: Label` name. Permanently disk-cached at `~/.qeth/contract_id/`. `describe_identity()` renders a multi-line badge: headline (name-tag › ContractName › ⚠ unverified) / provenance (deployed-date · deployer-label-or-cluster) / familiarity, whose verb is set by `context` — "interact" ("you've interacted N×"), "send" ("sent here N×"), or **"approve"** (the SPENDER of an approve: "approved to this spender N× before" · "called it M×", ⚠ "first approval to this spender" on a brand-new one). Counts come from the local tx cache (`TransactionCache.interaction_count`/`sent_to_count`/`approvals_to_count` — the last reads the spender out of `approve`/`increaseAllowance` calldata, since an approve's `to` is the TOKEN). Shown on the Contract: row of the details + signing + send dialogs — and an **approve additionally gets its own "Spender:" identity row** (the token Contract: row doesn't show who the allowance empowers): `_parse_approve` → `_make_identity_row(to_addr=spender, mode="approve")` in both `SignTransactionDialog` and `TransactionDetailsDialog`.
- `qeth/plugins/approvals/` — the Approvals tab (revoke.cash-style ERC-20 allowance manager). **Discovery is event-log based** (`ApprovalLogSource` in `qeth/transactions.py`): the explorer logs API (`module=logs&action=getLogs`, Etherscan-v2 keyed / Blockscout keyless) filtered by `topic0=Approval AND topic1=owner` returns every token's `Approval(owner,…)` log for the account in one query, windowed by block (~1000-row cap). This catches allowances set via `permit`/EIP-2612/an internal router call — not just the account's own top-level `approve` calldata — and costs a few windowed requests on a >10k-tx account instead of paging its whole history (the old tx-walk under-counted 0x7a: ~500 keyed / ~994 keyless vs 1019 on revoke.cash, because Etherscan throttles the ~180-page walk with no failover). `discovery.py` (Qt-free): `approval_pairs_from_log_rows(rows, owner)` extracts distinct ERC-20 pairs + the max block seen — advancing the cursor over EVERY returned row and stripping Blockscout's trailing-`None` topic padding (a real ERC-721 4-topic Approval still excludes); `approve_pairs_in(txs, account)` pulls pairs from the account's own `approve`/`increaseAllowance` calldata (now only a recent-tail patch, below); `fetch_allowances(client, owner, pairs)` multicalls `allowance(owner, spender)` and returns **`(found, read)`** — `found` = pairs read >0 (the caps), `read` = pairs whose call SUCCEEDED (incl. exactly 0). A pair in `read` but not `found` was definitively revoked; a pair in NEITHER had its call fail — and must NEVER be pruned (a transient RPC hiccup can't delete a real cap). `__init__.py`: `ScanWorker` windows the Approval logs from the cache's `last_block` (the incremental cursor = highest indexed Approval block, carried on `scan_done`), unioning candidate pairs and re-checking allowances every few windows → `rows_ready`; `pairs_zeroed` streams the read-as-zero pairs. Then a **recent-tx lag patch**: a logs indexer can trail chain head, so it reads ONLY the account's txs newer than `logs_head` (bounded by `RECENT_TX_PAGES=5`, never the full history), unions their approve pairs, and `merge_txs` those into the shared `TransactionCache` on the MAIN thread (the cache has no lock). `ApprovalsPanel` renders an always-expanded token→spender `QTreeWidget` — two columns (identity, allowance), coin icons via the shared `IconCache`, checkable leaves, `ItemIsAutoTristate` token nodes — with a bottom scan progress bar + Stop. Spender leaves show WHO the contract is via keyless Blockscout name-tags (`ContractIdentitySource.fetch_labels`, batched in the worker), revealing the spender's actual address on hover (hover-only, so a selected row keeps its readable name) (double-click or the explorer button/menu opens it on the chain's block explorer). When a spender has NO definitive name-tag, a **soft label** is shown in *italic* instead of the bare address — a self-reported, forgeable name flagged as lower-confidence: the spender's own ERC-20 name (keyless `multicall_erc20_metadata`, if it's itself a token — e.g. a Venus/Curve vault token) or its verified ABI contract name (`transactions.fetch_contract_display_name`: keyless Blockscout v2 `/api/v2/smart-contracts` first — it exposes proxy **implementation** names — then Etherscan v2 `getsourcecode` when a key is present, for the many contracts a single Blockscout instance hasn't verified; both **proxy-resolved** so a `BeaconProxy` reads as its implementation `VToken`, Etherscan via a second `getsourcecode` on the `Implementation` address, with bare proxy-shell names AND the generic `Vyper_contract`/`Solidity_contract` compiler placeholders dropped via `transactions.meaningful_contract_name`; when the explorer name is only that placeholder, the NatSpec `@title` is recovered from the verified `source_code`/`SourceCode` we already fetched (`transactions._natspec_title` — `@title` is devdoc, in the source COMMENTS, not the ABI), so a Curve LLAMMA reads "LLAMMA - crvUSD AMM" instead of a bare address). Resolved in `ScanWorker._fetch_soft_labels` (ERC-20 first, contract-name for the residual — those per-address explorer lookups run CONCURRENTLY, `_SOFT_NAME_WORKERS`, since serialising them is what made a big account's names crawl in over minutes — budgeted by `SOFT_NAME_HTTP_CAP=120`/scan + memoized) and persisted on the row as `spender_soft_label`. The worker's memo is **seeded from the cache's already-resolved names** (`known_soft_labels`), so the budget is spent only on STILL-UNNAMED spenders — progressive coverage across scans on a huge account, and a resolved name is never re-fetched or overwritten with `""` when a later scan's budget runs out before reaching it. Rendering: `_leaf_display(r, reveal)` returns `(text, italic)` — name-tag regular › soft label italic › address; hover reveals the address in **regular** weight (hover-only — the selected row keeps its name) (`_refresh_reveal` toggles the font via `_set_italic`). Token nodes read "SYM (0x…)" and, when the account actually HOLDS the token with a priced balance, carry a right-aligned **"$X at risk" pill** (`_RiskPillDelegate` paints it on the token node's Allowance cell; a distinct amber `(bg, fg)` pair like the account-tree label pills so it reads on any theme) — the wallet-balance USD value an approval could drain (`_token_risk_usd` = `token_balance/10ⁿ × price_usd`; the worker multicalls `balanceOf` and prices every HELD token, not just finite-cap ones since held tokens usually have unlimited caps). `token_balance` is on the row + persisted, so the pill paints from cache instantly. Allowances render compact via `_format_allowance` (`format_balance`'s `× 10ⁿ`, `∞` at ≥ 2²⁵⁵ — the approve dialog's threshold — so near-max sentinels don't show as 70-digit numbers), right-aligned with a gap (`_COL_GAP`) before the number. The USD value is **not shown** (it read as clutter) but is still computed — `ChainedPriceSource` in the worker prices each finite cap and the unit price is stored on the row so `_row_usd` = `amount × price` (recomputed after a reconcile) drives the by-exposure sort. The tree middle-elides with the horizontal scrollbar off (the Accounts-tab trick) and `stretchLastSection` **off** (QTreeView defaults it True, which force-stretched the last column and stranded the amount); both columns are `Interactive` with a manual split (`_layout_columns`/`_on_section_resized`) so the divider drags and the two always sum to the viewport. Columns are sortable (`_ApprovalItem.__lt__` + manual `sortItems`, not live `setSortingEnabled` which would re-sort on every hover-reveal `setText`): by **value at risk** per token (the Allowance column, **the default** — `_sort_col=1` descending, so the tokens whose approvals could drain the most real money bubble to the top for review; `_recompute_token_totals` sets each token node's `_USD_SORT_ROLE` to its at-risk USD = balance × price — a summed allowance cap would be ∞ for every token with any unlimited approval and tie them uselessly; not-held/unpriced tokens sort as 0) and by token A→Z (click the identity header). Spender leaves still sort by their own cap exposure (`_row_sort_value`, ∞ unlimited first). A small media-style Stop sits by the scan progress bar; every text button + menu item carries a themed `_icon(...)`. The primary action is a **single** morphing button (`btn_action`): "Modify" for a selected row, "Revoke (N)" once any boxes are checked — one text button instead of two keeps the action row narrow enough (~215px vs 393px) that the pane can size down and the identity column actually elides (the context menu keeps both Modify/Revoke per row for parity). The host `deleteLater()`s a finished worker, so the plugin drops `self._scan` on `finished` and guards `_stop_scan` with `shiboken6.isValid` (a stale wrapper otherwise crashed the account switch — covered by `test_approvals_stateful.py`). Each leaf can **Modify** (opens the shared review+sign flow — `host.request_transaction` — pre-filled `approve(spender, 0)`, editable) or **Revoke** (same, set to zero); checking several leaves and hitting Revoke runs them through `revoke_queue.py`'s `RevokeQueue` — one sign dialog at a time, advancing the moment each *broadcasts* (nonce-safe: `add_pending` records the pending tx before `on_broadcast`, so the next dialog resolves to N+1 via `pending_nonce_floor`). Optimism is bounded by an on-chain re-read: broadcast → "pending…", confirm → debounced `ReconcileWorker` reads `allowance` fresh (0 removes the leaf, else updates it). A reconcile applies whenever the **account/chain** still matches — it is NOT gated on the scan epoch (an epoch bump from a `_kick` between scheduling and completing used to silently drop a just-confirmed modify's update). Belt-and-suspenders: `on_activated` re-reads the shown caps when the loaded-for guard skips a full re-scan, so a change made while away still surfaces on return. `on_cancel` (threaded through `Host.request_transaction`) aborts a batch; `_invalidate` aborts on account/chain change + shutdown. **Discovered state is cached** (`cache.py` `ApprovalsCache` at `~/.qeth/approvals/<chain>/<addr>.json` — rows + `last_block`): re-opening paints the last-known caps instantly (no cold scan / progress bar), then a silent incremental scan refreshes the tail + re-checks all allowances (`known_pairs` seeds the worker so a cleared tx cache doesn't lose them). A completed scan `prune_zeroed`s ONLY caps it definitively read as zero (revoked elsewhere) — a cap it couldn't re-read survives — and persists `last_block` = `logs_head`; a reconcile persists too, and `ReconcileWorker` reports a value only for pairs it read (found>0 else 0), OMITTING failed reads so `_on_reconciled` leaves those leaves untouched. It also subscribes to `TransactionsPlugin.tx_confirmed`: a confirmed tx whose receipt carries an `Approval(owner=account, …)` log (`approval_pairs_from_logs`) refreshes the list from ANY path (Send / a dapp / our dialog) — a targeted reconcile if the pair is already shown, a full re-scan if it's new (so it works whether the sign flow switched tabs or not). A scan **stopped** (or failed) mid-walk clears `_loaded_for` so the next activation resumes; the cursor still advances to `logs_head` so the resume re-windows from there, not from block 0. No rescan button — refresh is automatic on open (a context-menu "Rescan" remains). The scan progress bar shows no `%p%` text (it inflated the box) and the Stop button (Ignored vertical) fills to the bar's own height, so they line up under any theme (verified across 12 styles). A flat select-all/none icon button (`btn_select_all`) checks/unchecks every leaf in one click for whole-account batch revokes; `+`/`−`/`*` on the tree select-all/none/invert (main-row and keypad). A **browser-style find bar** (Ctrl+F via `act_find` scoped to the panel, or the `btn_search` toggle, or the row context menu's "Filter by this spender/token") filters the tree (`_apply_filter`, `setHidden` only — selection/sort/pills untouched): a token matches on its address OR symbol/name → its whole subtree shows; else each spender leaf matches on its address OR name-tag OR soft label → only matching leaves show, under any token that has one (so filtering by an exchange contract surfaces exactly the tokens approved to it). Re-applied after each streamed batch; `clear()` resets it on account/chain switch — mirrors the Accounts tab's `_SearchEdit`/`_show_search`/`_hide_search` pattern. **The bulk select operations respect the filter**: `+`/`−`/`∗` and the select-all button act only on `_selectable_leaves()` (non-hidden while filtering, else all) and set the LEAVES directly (not the token node, whose auto-tristate would reach hidden children) — so you can't tick something you can't see; and `_on_item_changed` undoes a token-node checkbox's auto-tristate propagation onto its filter-hidden leaves, keeping a subtree tick scoped to the visible rows. `btn_action`'s width is locked to max(Modify, Revoke) so the icon buttons to its right don't jump under the cursor when it morphs. `_add_row` is an upsert so re-painting cached rows then fresh scan results doesn't duplicate. Depends only on the shared token/tx modules + the `transactions` plugin (`requires=("transactions",)`).
- `qeth/icons.py` — disk+memory icon cache (`~/.qeth/icons/`) + `bundled_native_icon` / `bundled_chain_icon` lookups
- `qeth/rpc.py` — aiohttp HTTP+WS JSON-RPC server on `127.0.0.1:1248` (Frame-compatible). Also serves qeth's own **Tron provider** (`_tron_dispatch`, docs/tron.md "Phase 4"): `tron_accounts`/`tron_requestAccounts` (= `Store.default_for(TRON)[0]` as `T…`), `tron_network`, `tron_node` (the injected TronWeb's HTTP provider — `wallet/*`/`walletsolidity/*` to the Tron chain's node with failover, `v1/*` to TronGrid, nothing else), `tron_signTransaction` (decode `raw_data_hex`, must re-encode to the same bytes + match `txID`, owner = the connected account → `TronSigningRequest` with `origin` → read-only `TronSignTransactionDialog` → signature only; the dapp broadcasts — often via its own node — so the UI records the pending row at signing with `Transaction.rebroadcast=False`: watched, never re-sent). Tron history catches transactions sent elsewhere via `TronActivityCheckWorker` (the account's `latest_opration_time` vs the newest row — Tron's nonce poll), `tron_signMessage` / `tron_signTypedData` (hot wallets: `Signer.sign_tron_message`), and the `tronAccountsChanged` push. **`qeth_status`** (the `qeth_` namespace — refused to web-origin callers) feeds the connectors' status views: the network selected in qeth + that family's account, and for `params[0].origin` the networks the site is CONNECTED to (`site.connections`: each network it obtained an account / a signature on — reported by `provider.js` via `qeth_siteConnected` (own origin only; re-sent on every state refresh; the page's own reads, incl. the Tron adapter's auto-connect `tronWeb.defaultAddress` read, not the provider's refreshes) plus `_TRON/_EVM_SITE_METHODS` seen server-side; per origin in `_site_families`). The status views show only a connected site's networks, else qeth's selected one.
- `extensions/webext/tronweb/` + `extensions/falkon/qeth_connector/tronweb/` — the vendored, UNMODIFIED TronWeb npm dist (sha256-pinned in `build.py`, mirrored byte-for-byte). The shared `provider.js` always injects a small Tron stub (`window.tron` TIP-1193 + TIP-6963, legacy `tronLink`/`tronWeb` only where absent) and loads TronWeb into the frame on first Tron use — the extension via `chrome.scripting.executeScript` (MAIN world, the requesting document; the `scripting` permission), Falkon via its bridge's native `runJavaScript` into the frame whose relay holds a SafeJsWorld token.
- `qeth/assets/{native,chains}/*.png` — bundled logos; shipped via `pyproject.toml` `package-data`

## Dev / Run

Use **uv** (not raw `python -m venv` / `pip`):

```bash
uv venv --system-site-packages    # IMPORTANT: pulls in system PySide6
uv sync --inexact                 # installs from uv.lock (reproducible)
uv run python -m qeth
```

`uv.lock` is committed and pins every transitive dependency by hash.
`uv sync --inexact` reads the lock and installs exactly those
versions without touching packages already present from
`--system-site-packages` (notably system PySide6). Use `uv lock`
to regenerate after editing dependencies in `pyproject.toml`.

**Bumping / security.** `uv lock --upgrade && uv sync --inexact && uv audit`.
`uv audit` checks the locked deps against the advisory DB (it's how the
aiohttp CVEs were caught). A `[tool.uv] exclude-newer = "1 week"` supply-chain
policy means a bump never adopts a release younger than ~1 week (rolling,
evaluated at resolution time — no date to maintain); `ty` is exempted and
fresh security fixes are pulled forward per-package — see the comments in
`pyproject.toml`.

**The lock is what ships.** The AppImage and Flatpak install exactly the
`uv.lock` versions, hash-checked: `dist/lock-export.sh OUTDIR EXTRA…` exports
`requirements.txt` + a pinned setuptools (`build-backend` group) and the builds
run pip with `--require-hashes --no-build-isolation` (so qeth itself, and any
dep that falls back to its sdist, builds with the pinned setuptools; the lock
has no sdist-only deps since ledgereth/ledgerblue left it). Helios comes from `dist/fetch-helios.sh` (pinned version +
sha256); appimagetool + its runtime and the manylinux image are pinned too.
`scripts/release.sh` gates on the lock first: in sync, `uv audit` clean, and not
behind on any shipped package (else bump, test, commit — or
`QETH_ALLOW_STALE_LOCK=1`). The **.rpm** deliberately doesn't follow the lock —
it takes most of its stack from Fedora's own packages. The **.debs** still
`pip install` from PyPI ranges (same fix pending, needs the VMs to test).

`--system-site-packages` is load-bearing on Linux desktops. The PyPI
`PySide6` wheel ships its own Qt without the qt6ct/KDE platform-theme
plugin, so the user's qt6ct/Breeze/Kvantum setup is silently ignored.
System Qt has the plugin and everything renders correctly. Fallback
for systems without system PySide6: `uv pip install -e '.[bundled]'`.

**Caveat it creates:** because the venv inherits the system site-packages,
a module qeth imports but doesn't *declare* can be silently satisfied by a
distro package — and break on a self-contained / non-Linux install. This
already bit `cryptography` (Frame-import only; now the `frame` extra +
guarded import). When adding an import, declare it (core dep or an extra);
don't lean on system-site-packages.

### Ledger: Speculos locally, a real device for the final check

`scripts/speculos.sh test [nanos|nanox|nanosp]` runs `tests/test_ledger_speculos.py`
(marker `speculos`, off by default) against Ledger's Speculos emulator running
the real Ethereum app: it signs every flow through the production path
(`LedgerSigner` → `run_ledger_hid_job` → `ledger_app` over Speculos' APDU
socket), presses the device's buttons through the REST API, and recovers each
signature against Speculos' test seed. Containers only (podman or docker — the
Speculos image bundles qemu-arm). Pins: the Nano S app is built from app-ethereum
1.16.1-lns (its last, what real Nano S devices run; Ledger dropped the Nano S in 1.17 and in Speculos 0.25.7) in
`ledger-app-builder-lite:4.3.0` and emulated by Speculos 0.25.5; the Nano X /
S Plus run the 1.24.0 release ELFs (sha256-pinned) on Speculos 0.27.4, pinned by
digest (no version tag past 0.25.13; app 1.24 needs API level 27). Stax/Flex
(touchscreens) aren't driven yet. `scripts/speculos.sh qeth MODEL` launches qeth
itself against the emulator (`QETH_LEDGER_SPECULOS=host:port`). A real Nano S /
Nano X only has to confirm the USB-HID layer: `scripts/ledger_probe.py [--sign]`
(model, app version + settings, first address; `--sign` signs a text message and
checks it recovers).

### Trezor: the firmware emulator locally, a real device for the final check

`scripts/trezor-emu.sh test [safe3|safe5]` runs `tests/test_trezor_emulator.py` (marker
`trezor_emulator`, off by default) against Trezor's own Linux builds of release firmware
2.13.1 (data.trezor.io `emulators-new`, sha256-pinned), each headless in a small Debian
container (pinned by digest) with SDL3 — the binaries are Nix builds, so their loader is
patched with patchelf as trezor-user-env does. Loaded with the test seed "all" × 12; UDP
on loopback (Safe 3 21324, Safe 5 21334; the debug link is the next port), which qeth
reaches through trezorlib's `TREZOR_PATH` (`scripts/trezor-emu.sh qeth` launches qeth
against one). The debug link reads screens (`read_layout`) and presses (`press_yes` /
`press_no`, both layouts). Emulator builds accept Trezor's production-signed definitions,
so the tests use real ones (`tests/data/trezor_definitions_sample.tar.xz`).

### Windows: Wine locally, GitHub for the final check

`scripts/wine.sh setup` builds a Wine prefix (`~/.wine-qeth`) with Windows uv +
Python and a venv at `C:\qeth-venv` synced from the same `uv.lock`;
`scripts/wine.sh pytest` runs the suite there (~2 min), `scripts/wine.sh qeth`
launches the app. `scripts/wine.sh build` runs the PyInstaller onedir recipe
(`dist/windows/`, see its README), `installer` wraps it with Inno Setup
(`qeth.iss` — never change its `AppId`), and `smoke [installer]` launches the
built `qeth.exe` (or installs, runs and uninstalls the setup.exe) on a clean,
Python-less prefix inside `unshare -rn` + Xvfb (own loopback, so it never
fights a running qeth for port 1248; the launched app is tracked by PID —
never `pkill -f`, which matched the calling shell's own command line).
`.github/workflows/windows.yml` is the real-Windows run: tests, then the same
build + smoke (`dist/windows/smoke.sh`) + installer round-trip, uploading the
zip and the setup.exe. `scripts/wine.sh`'s
comments carry the Wine workarounds (an `icuuc.dll` stub —
`scripts/wine/icuuc_stub.c` — since Qt6Core links Windows' system ICU; the ICC
profile Qt's windows plugin would choke on; fonts for offscreen Qt; Wine drops
every host `QT_*` var). Code that's POSIX-only must gate on
`sys.platform == "win32"` (not `hasattr`/`ImportError`) — mypy narrows on it, and
the Windows run type-checks the win32 branches.

### Static checks / gates

`uv run pytest` enforces, over the whole package:

- **mypy** (types) — `tests/test_typing.py`, config in `[tool.mypy]`.
- **ruff** (lint) — `tests/test_lint.py`, ruleset in `[tool.ruff.lint]`:
  `E9` + `F` (pyflakes) + `RUF012` + `UP` (py311 annotation modernization).
  `E402` (lazy imports are intentional) and `UP031` are deliberately off.
  ruff is a standalone binary (no `python -m ruff`) — the gate resolves it
  via `shutil.which`.

`scripts/check.sh` runs ruff + mypy + **ty** (Astral's preview type checker)
in one shot. ty is **not** a gate (it was a 0.0.x preview when adopted); run it for extra signal.
It doesn't follow `include-system-site-packages` into the system PySide6, so
the script injects that path (derived from PySide6's location) — without it
ty floods ~100 phantom unresolved-import errors. Checked that way the
package is **not** ty-clean: there's a standing baseline of ~27 diagnostics
(ty 1.3.0, 2026-12) — mostly ty not narrowing `object`-typed values
(multicall results' `.success`/`.value`, `object` callables), plus a few
one-offs and findings from third-party stubs (PySide6 `QtCore.pyi`,
zxing-cpp). mypy accepts all of it. Treat a jump above that baseline as the
signal. mypy, ruff, and ty are all **dev-only** deps
(`[dependency-groups] dev`), so a runtime/`--no-dev` install pulls none of
them. Optional features that need a heavy dep go behind an extra mirrored
into `dev` (`simulate` → py-evm, `frame` → cryptography) so their tests run.

**Extra signal (not gates), all via `uvx` so they don't touch project deps:**
- `uvx deptry .` — declared-vs-imported dependency hygiene (catches the
  cryptography-class "imported but undeclared" bug). Config in `[tool.deptry]`.
  Run after touching imports/deps.
- `uvx detect-secrets scan --baseline .secrets.baseline` — secret scan. The
  committed `.secrets.baseline` records the known test-fixture keys/hex (e.g.
  `_TEST_PRIV`), so a run flags only NEW potential secrets. It also holds the
  scan's settings, incl. an `--exclude-files` pattern for the Ledger data files
  (`qeth/data/ledger_eip712_filters.json`, `tests/data/ledger_*.json` — public
  signatures and APDUs by the thousand). After adding intentional fixtures,
  update it with the same `--baseline` command (it keeps those settings and
  adds the new findings — review them); a fresh `scan > .secrets.baseline`
  would drop the exclusion.

## Conventions

### Plugin architecture: registry + manifests, restart-to-apply toggles

The UI is composed of `Plugin`s (`qeth/plugin.py`) mounted in `Slot`s; each
plugin owns its widget, workers, caches, and lifecycle, and reaches siblings
only through the typed `Host` protocol (implemented by MainWindow). **Adding a
plugin = a package under `qeth/plugins/<id>/` + one `PluginManifest` entry in
`qeth/plugins/registry.py`.** The manifest carries `id, title, factory
(lazy-imports the package), slot, order, required, requires, hides_chain_selector,
persists_header, description` — the same shape a setuptools entry-point would
resolve to, so external/paid "assembly" plugins can be discovered later with no
change to consumers.

- **On/off**: `Store.disabled_plugins` (a set of ids) is read once at startup by
  `registry.enabled_manifests(store)`; a disabled optional plugin is never
  constructed *and* never imported (only the lazy factory imports it).
  **Restart-to-apply** — Settings stages plugin choices until OK. The labeled
  **Settings** button on the right slot's tab row (`Slot.set_corner_widget`)
  and the tray's Settings action open the same dialog, with RPC URLs, the
  Etherscan key, plugin choices, and transaction notifications. `wallets` +
  `transactions` are `required=True`
  (account source / composer+sign+watcher service layer) and can't be disabled.
- **Reaching an optional sibling**: `host.plugin(id) -> Plugin | None` (never a
  `host.<name>_plugin` attribute). Callers MUST handle None — e.g. the 7
  TransactionsPlugin→TokensPlugin live-balance relays. MainWindow's
  `tokens_plugin`/`ens_plugin` convenience properties are `Optional`; every
  consumer guards them. App-wide services a disabled plugin would otherwise own
  live on MainWindow (the token `IconCache`), so siblings keep working.
- **Keyboard nav is plugin-declared**: a plugin returns its focusable list from
  `Plugin.focus_widget()` (default None); MainWindow's `_collect_tab_stops`
  gathers those (wallets first, then right-slot plugins in tab order), so
  Tab/←→ navigation and the focus-aware selection wiring reach it. A new plugin
  joins nav automatically — and *can't* silently break it by consuming arrow
  keys, since the `_TabCycleFilter` (installed on every focus widget) sees
  ←/→ first. (This is how the approvals tree's own `+/−/*` handler coexists
  with tab nav — the filter consumes ←/→, passes the rest through.)
- **Not yet done**: per-plugin package moves (helpers still at `qeth/` top level);
  a multi-select selection broadcast (deferred to the portfolio plugin).

### Chain families: hex addresses inside, the family's form at the edges

A `Chain` has a `family` (`qeth.chains.EVM` / `TRON`). Every address in the
store, caches, Qt item roles and calldata is the internal `0x` + 20-byte form —
the same body a key has on EVM and Tron — and is converted only for display /
input / wire (`qeth.address.codec_for(chain)`; TronGrid wants `41…` hex, Tronscan
and users `T…`). base58 is case-sensitive, so a `T…` string must never be
`.lower()`-ed or used as a key. Native amounts go through
`qeth.chain.native_amount(raw, chain)` (TRX has 6 decimals). Accounts carry
`family` when not EVM (`store.account_families`: a hot wallet serves both, a
device/watch-only record one); the wallet tree lists the current chain's
family. Plugins declare `PluginManifest.families` (ENS / Approvals are EVM-only
and hide on Tron via `Slot.set_plugin_available`); signer backends declare
`SignerPlugin.families`. The EIP-1193 side is EVM-only: the RPC server serves
`Store.dapp_chain()` (the last EVM chain while the UI is on Tron) and never
lists a non-EVM chain; Tron dapps get their own `tron_*` provider. Each family has its own connected account
(`Store.default_for(family)`; double-click / Connect set the one of the family
on screen) — `default_account` is the EVM one, what `eth_accounts` serves, and
must never become a Tron-only account. Tron transactions have no nonce (`Transaction.nonce =
-1`; lists order by `Transaction.order_key`) and report their fee
(`Transaction.fee`).

### On-chain math: always `Decimal`, never `float`

Native amounts (wei → ether) and ERC-20 amounts must go through
`qeth.chain.wei_to_ether(wei) -> Decimal` or
`TokenBalance.balance` (also `Decimal`). Double float has ~15–17
sig digits; wei has 18 decimal places. `wei / 1e18` silently corrupts
the last digits, and the bug compounds when the value reaches tx
construction or comparisons. `float` is fine for non-money: HTTP
timeouts, TTLs, UI sizes, animation frames.

### PySide6 signals: `Signal(object, ...)` for big ints (and any container holding them)

`Signal(int, ...)` maps to `qint32` and overflows past ~2.1×10⁹. Any
signal carrying wei, gas, block numbers, nonces, or token amounts
must use `Signal(object, ...)`.

The trap is bigger than it looks: PySide6 also marshals the *contents*
of container parameters declared as `dict` / `list` / `tuple`, so
`Signal(int, dict)` overflows when any dict value is a big int (we
hit qint64 overflow at ~3.2×10¹⁹ on raw ERC-20 balances). Treat
container parameters carrying chain values the same way — use
`Signal(..., object, ...)` not `Signal(..., dict, ...)`. `int` is
fine only for small, bounded primitives (list indices, derivation
indices, table rows, page numbers).

**Chain ids are NOT bounded** — dapps add chains via
`wallet_addEthereumChain` with ids above qint32 (Palm = 11297108109),
so a chain-id parameter uses the string-typed 64-bit form:
`Signal(QULONGLONG, ...)` with `from qeth import QULONGLONG` (an
`Any`-typed `"qulonglong"` — PySide6 accepts C++ type names as
strings, but the stubs type Signal's args as `type`, so the bare
string literal trips mypy). `"qulonglong"` round-trips any practical
chain id exactly — verified up to 2⁶³⁺. Money values stay `object`:
uint256 outgrows *any* Qt integer type — 10 ETH = 10¹⁹ wei already
exceeds qint64.

### Dialogs subclass `qeth.dialog.Dialog`, not `QDialog`

Every dialog inherits `Dialog` (`qeth/dialog.py`), which on first show
applies two house standards to its layout, both font-derived (so they
track the user's Qt font, not a pixel count):

- **Edge margins** — half a line-height on every side. Don't set the
  outer `setContentsMargins` per dialog (that's what made some dialogs
  crowd their content against the frame, others over-pad).
- **Paragraph spacing** (the GNOME-2-HIG rule). Treat each logical group
  — a value, a description, an input, the button row — as a *paragraph*:
  tight gaps *within* a paragraph, a wider gap *between* them. The base
  couples the two: the top-level box layout gets `group_spacing` (the
  BETWEEN-paragraph gap) and every form gets `item_spacing` rows +
  `label_spacing` columns (the WITHIN-paragraph rhythm). `group_spacing`
  is **2×** `item_spacing` — a clear paragraph break. Don't hand-set a
  form's `setVerticalSpacing` — the base owns it now. (A always-present-
  but-empty `QLabel` between paragraphs reads as an *extra* gap because
  an empty label still claims a font line — `setVisible(bool(text))` it;
  see the status-label note below.)

It also replaces **macOS's QFormLayout defaults** on every form in the dialog
(`pin_form_defaults`): QMacStyle centres a form and keeps its fields at
their size hint, so line edits rendered as short boxes mid-dialog (a Mac
report of the chain-RPC dialog). Only those Mac defaults are replaced, so it's
a no-op elsewhere and an explicit policy survives. A form OUTSIDE a `Dialog`
(a main-window panel) doesn't get it — call `pin_form_defaults` yourself.

So just build `VBox[ form, …, buttonBox ]` and inherit it: the button row
sits a clear gap below the content — no per-dialog `setSpacing`/
`addSpacing` for the outer rhythm (those fight or double the standard).
**A label that captions a non-form widget** (a QTextEdit, a list) must be
grouped *with* it in a sub-`VBox` at `item_spacing(self)` so the two read
as one paragraph — otherwise the between-paragraph gap pushes them apart
(see `prompt_text`, `ChainRpcDialog`'s picker, `SignatureResultDialog`).
**An always-present-but-usually-empty status label** (validation hints)
must `setVisible(bool(text))` — an empty `QLabel` still claims a font line,
which reads as a stray paragraph gap (see `AddHotWalletDialog._set_status`).

Two timing details the base handles, both load-bearing on large-font
themes: the spacing is applied from `setVisible` (**before** Qt sizes the
window — doing it in `showEvent`, after the geometry was committed,
overflowed and clipped content); and `showEvent` grows the window height
to a word-wrapped label's real `heightForWidth` (Qt's auto-size uses the
label's wide ~1-line hint, so a label that wraps to several lines at the
real width would otherwise clip). A dialog with a genuinely bespoke layout
can set `_auto_spacing = False` to keep only the margins. Mixin dialogs
keep the mixin first: `class SendTokenDialog(_EventPreviewMixin, Dialog)`.

For one-off text prompts use `dialog.prompt_text(...)` (a `Dialog`-based
`QInputDialog.getText` replacement, so it inherits the margins) rather
than `QInputDialog`. Pass `password=True` to mask, `wide=True` for a
field holding a full address. Any field that holds a 0x address sets
`setMinimumWidth(address_field_min_width(self))` so the address shows
without horizontal scroll.

### Long-lived QThreads

Don't park a `QThread` in a single attribute slot (`self._worker = …`)
that gets reassigned on the next refresh. Overwriting drops the
previous worker; if it's still running, Qt's QThread destructor
`abort()`s the whole process. Track workers in a `set[QThread]` and
let them self-evict via the `finished` signal (`MainWindow._start_worker`
in this codebase is the pattern).

### Ledger / hidapi: one thread, always

hidapi (the USB-HID layer `ledger_app.py` sits on) is **not** thread-safe — its
macOS backend ties the open handle to the thread's CoreFoundation run-loop,
so a handle opened on one transient Qt worker and touched from another
corrupts state and hangs/crashes. **Never open a Ledger (`ledger_app.connect`,
`HidTransport`) from a worker thread directly.** Route every Ledger op through
the single-thread service: `run_ledger_hid_job(fn)` (`qeth/ledger_hid.py`) runs
`fn` serialized on one process-lifetime thread and blocks for the result.
Discovery batches paths into one job; signing does the device-holds check +
the sign in one job (one session). Each job opens the device and closes it in
a `with connect(device)` block — don't keep a transport across jobs.

### Type checking: mypy enforced over the whole package

`tests/test_typing.py` runs `mypy` (config in `pyproject.toml`
`[tool.mypy]`) and fails the suite on any type error, so type hints are
enforced, not decorative. The `files = [...]` list covers the whole
package — Qt-free core **and** PySide6 UI layer — with no per-module
error-code exceptions. `check_untyped_defs` is on, so even unannotated
function bodies are checked. When adding a module, add it to `files`;
run `uv run mypy` to check directly.

- `chain.py` is the typed↔untyped seam: it `cast()`s our plain
  `str`/`dict` to web3's `ChecksumAddress`/`TxParams`/`BlockIdentifier`
  at the call boundary, and declares the lazy `_ensure_heavy_imports`
  names under `if TYPE_CHECKING:` so mypy resolves them.

**Use scoped Qt enum access** — `Qt.AlignmentFlag.AlignLeft`, not the
deprecated flat alias `Qt.AlignLeft`. The flat form works at runtime but
isn't in the PySide6 stubs, so it trips `attr-defined`. (The codebase was
migrated off the flat aliases; keep new code scoped. To find the scope
for a flat member, `type(Qt.AlignLeft).__name__` → `AlignmentFlag`.)

Qt gotchas the enforced check surfaces:
- Widgets/actions built lazily in a `_build()` method are `Optional[...]`
  — guard or `assert ... is not None` (capture a local first inside
  nested closures, which don't inherit the guard's narrowing).
- `QByteArray` → `bytes(qba.data())`, not `bytes(qba)`.
- A mixin that depends on its host class's attributes declares them under
  `if TYPE_CHECKING:` (see `_EventPreviewMixin`).
- Qt method bindings are positional-only (kwargs raise at runtime, and
  mypy won't catch it — stub/runtime gap); constructors usually take
  kwargs. `parent()`/`instance()` return the base type — narrow with
  `isinstance` before calling subclass methods.

### Use the chain abstraction, don't reinvent JSON-RPC

`qeth/chain.py` `EthClient` already has `get_balance`,
`get_block_number`, `chain_id`, `get_transaction_count`, `gas_price`,
`max_priority_fee`, `estimate_gas`, `call`, `send_raw_transaction`,
plus a low-level `rpc(method, params)` escape hatch. Don't write
ad-hoc `urllib` + JSON wrappers in new code — extend `EthClient`.

### Token discovery is a pluggable abstraction

Add new providers by implementing `qeth.tokens.TokenSource`
(`list_balances(chain, address) -> [TokenBalance]`, `supports(chain)`).
Add new curated whitelists by implementing `TokenListSource.fetch_entries`.
Per-source failures must be tolerated — one bad source never takes
the index down.

### Frame compatibility

The JSON-RPC server listens on `127.0.0.1:1248` (HTTP + WebSocket on
the same port, CORS open) so the Frame browser extension connects
unchanged. Wallet methods (`eth_accounts`, `eth_chainId`,
`wallet_switchEthereumChain`, `wallet_addEthereumChain`,
`wallet_getEthereumChains`, `web3_clientVersion`, `eth_coinbase`) are
handled locally; everything else is proxied to the current chain's RPC URL.
`eth_coinbase` is the USER's account — proxied, it returned whatever
address the RPC provider's node reports.
Signing is wired: `personal_sign` / `personal_signMessage`,
`eth_signTypedData[_v3/_v4]` and `eth_sendTransaction` go through
`signer_bridge` to the sign dialog. `eth_sign` is **refused** (it signs
arbitrary 32-byte digests — a blind-signing footgun; the error tells the dapp
to use `personal_sign`), and `eth_signTransaction` returns `-32601` (use
`eth_sendTransaction`).

**A wallet-namespaced method must NEVER reach `_proxy`.** `_dispatch`
ends with a prefix guard (`_WALLET_NAMESPACES` = `wallet_` / `frame_` /
`metamask_` / `personal_` / `tron_`) that turns anything unhandled into a clean
`-32601`. `personal_` is in there because on a node it's the KEYSTORE
admin namespace (`personal_unlockAccount`, `personal_newAccount`) — never
something to forward to the user's provider; qeth's own `personal_sign`
is handled well before the guard. A node
can't serve these, so proxying buys nothing and costs a chain request —
plus a walk of every fallback RPC on a 4xx. This replaced a name-by-name
denylist that kept missing methods: the Frame Companion extension asks
for `wallet_getEthereumChains` on every reconnect (MV3 service workers
restart constantly) and pings `web3_clientVersion` on a 30-second
`chrome.alarms` timer, so both were hitting the user's Ethereum RPC
several times a minute. Same rule for `eth_subscribe`: only the four
real node types (`newHeads`, `logs`, `newPendingTransactions`,
`syncing`) are proxied, Frame's five wallet-event types
(`accountsChanged`, `chainChanged`, `networkChanged`, `chainsChanged`,
`assetsChanged`) register a local subscription, and anything else is
refused rather than forwarded.

`wallet_switchEthereumChain` from dapps changes the runtime chain
only — the user's persisted default (set via the toolbar) survives
restarts. UI changes persist; RPC chain switches are session-only.

## External services / URLs

- **DRPC** (`*.drpc.org`) — default RPC for all five chains. Cloudflare
  in front rejects the default `Python-urllib/x.y` User-Agent with HTTP
  403 / "error code: 1010"; any urllib code must set
  `User-Agent: qeth/0.1`. `aiohttp`'s default UA passes through.
- **Blockscout** — token-discovery (`eth.blockscout.com`,
  `optimism.blockscout.com`, etc.). Etherscan-compatible v1 API at
  `/api?module=account&action=tokenlist`; returns mixed ERC-20/721/1155
  so filter on `type`. Mainnet is slow for high-activity addresses.
  **Keyless, the v1 `/api` is capped at 10 requests per clock hour per IP,
  per instance** (all modules share it; probed 2026-09-13 via the
  `x-ratelimit-*` headers — Blockscout is retiring the per-instance API for
  its keyed PRO API). REST **v2** (`/api/v2/...`) still allows ~180 per 30 s,
  so the recurring reads use it via `token_discovery.blockscout_v2_items`
  (keyset-paged 50 rows; null cursor fields must be dropped): tx history
  `/api/v2/addresses/{addr}/transactions?filter=from`
  (`block_number=N+1&index=0` = at or below block N) and token discovery
  `/api/v2/addresses/{addr}/tokens?type=ERC-20`. The remaining v1 callers
  (activity `tokentx`/`txlistinternal`, `getabi`, the approvals/vault-
  provenance `getLogs`) degrade to 429 without an Etherscan key.
- **Blockscout metadata service** (`metadata.services.blockscout.com/api/v1/metadata?addresses=…&chainId=…`)
  — the Open Labels Initiative dataset. Public address name-tags
  ("AladdinDAO: Deployer", "Binance: Hot Wallet"), **free + keyless**,
  batched, chain-aware. This is where qeth gets deployer/address labels —
  Etherscan has the same data but paywalls it behind PRO
  (`module=nametag` → "API Exclusive endpoint"). Response: `addresses[CHECKSUM].tags[]`,
  each `{name, tagType, ordinal}`; use `tagType=="name"`, highest ordinal.
- **ENS name discovery** — four keyless sources, unioned in `EnsNamesWorker`.
  **BENS** (`bens.services.blockscout.com/api/v1/{chainId}/addresses:lookup?owned_by=true`)
  is keyed on the registry **controller** (the `owner` field; it does *not*
  populate `registrant`), so it misses a name you hold as the registrant (the
  NFT) but whose manager is delegated elsewhere — a common DAO setup, e.g.
  crv.eth (owner 0x7a16…, manager 0x3941…). To close that gap qeth enumerates
  the BaseRegistrar (`0x57f1…ea85`) ERC-721s the address holds via Blockscout's
  NFT API (`/api/v2/addresses/{addr}/nft?type=ERC-721`; tokenId =
  uint256(labelhash), no name in the metadata) and reverses each tokenId to a
  name via the **ENS metadata service** (`metadata.ens.domains/mainnet/{registrar}/{tokenId}`
  → `{name}`). Mainnet only; skips labelhashes BENS already returned. See
  `lookup_registrant_names`.
  **BENS also has outright GAPS** — verified 2026-09-05, it 404s
  `staging.curve.eth` (a two-day-old unwrapped subnode) by namehash AND by name
  while serving its older siblings — so two more sources fill them in.
  The **ENS subgraph** (`lookup_subgraph_names`): its *legacy hosted* endpoint
  `api.thegraph.com/subgraphs/name/ensdomains/ens` is alive, **keyless** and at
  chain head (the *decentralized gateway* is the key-gated one), and ONE aliased
  query answers all three roles (`owner` / `registrant` / `wrappedDomains.owner`)
  with labels healed. **Hard rate-limited** (429, no `Retry-After`) → one request
  per load, no retry, and a failure arms a cooldown (`reset_subgraph_cooldown()`
  in tests). Skips unhealed `[labelhash].parent.eth` names (writes take the
  *string*) and registrations past grace (the NFT reads as ours till re-registered).
  The **NameWrapper sweep** (`lookup_wrapped_names`): enumerate the ERC-1155s held
  (`nft?type=ERC-1155`), read each name from `NameWrapper.names(node)`
  (`0x20c38e2b`, DNS-encoded) — so a wrapped **subname** is named with no indexer
  and no labelhash preimage. Co-reads `ownerOf(node)` and keeps only what the
  wrapper says is held *now*: the NFT index can be stale, an EXPIRED wrapped name
  still lists but reads owner 0, and a `source="registrant"` row is never dropped
  later. **Hash-healing has no keyless service today** — ENSRainbow / ENSNode
  (`api.ensrainbow.io`, `*.ensnode.io`) resolve to deleted deployments despite
  their docs. Under all four, `EnsPlugin._cached_names` merges the disk cache into
  every render, so a name they ALL lose isn't forgotten — it just has to prove
  itself on-chain (the `cached` source).
- **Curve** — official domain is `curve.finance` (**not** `curve.fi`,
  which 404s on most paths I tried). API base
  `https://api.curve.finance/v1/`, OpenAPI spec at
  `/v1/openapi.json` — pull that when looking for an endpoint rather
  than guessing path shapes. Per-chain tokens at
  `/v1/getTokens/all/{ethereum|optimism|polygon|arbitrum|base}`.
- **Ledger CAL** (`global.api.prd.ledger.com/cal/v1`) — Ledger's signed
  metadata service. Keyless: `/tokens` (bulk-listable with `network=<id>`; a
  bare `chain_id=` filter is IGNORED in listings and returns every network;
  cursor in the `x-ledger-next` response header, sent back as `cursor=`),
  `/networks`, `/certificates`; ETag = the dataset commit (weak `W/"…"`).
  `/dapps` (ERC-7730 calldata descriptors, EIP-712 filters) is 403 without a
  partner origin token. Ledger's proxy lookup POSTs calldata and its trusted
  names need a per-signature device challenge — qeth uses neither.
- **TrustWallet assets** — bundled logos sourced from
  `github.com/trustwallet/assets/master/blockchains/<slug>/info/logo.png`.
- **Token icons** — `logoURI` field in the tokenlists.org schema
  (Uniswap, CoinGecko, 1inch). Curve has no `logoURI`; we derive
  `curve-assets/main/images/assets/<addr_lower>.png` which works for
  Ethereum addresses and 404s silently elsewhere (the icon cache
  swallows failures).
