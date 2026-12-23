"""Access-list selection, fee comparison and signed payload coverage."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from itertools import islice
from types import SimpleNamespace

import aiohttp

import pytest
from eth_account import Account
from eth_account.typed_transactions import TypedTransaction
from eth_keys import keys
from eth_utils import keccak
from hexbytes import HexBytes

from qeth import access_list, async_chain, retry
from qeth.chain import ChainError
from qeth.chains import DEFAULT_CHAINS
from qeth.hot_wallet import HotWalletSigner
from qeth.signing import (
    SignerError, SigningRequest, parse_send_transaction_params, signed_eip1559_tx,
    signed_tx_uses_access_list, unsigned_eip1559_tx,
)

ETH = DEFAULT_CHAINS[0]
SENDER = "0x0000000000000000000000000000000000001234"
TARGET = "0x0000000000000000000000000000000000005678"
KEY = "0x" + "00" * 32
COLD = "0x" + "33" * 20
LIST = ((COLD, (KEY,)),)


BLOCK_HASH = "0x" + "12" * 32
HEAD = {"number": "0x7b", "hash": BLOCK_HASH}
CALL = access_list.AccessListCall(SENDER, TARGET, "0x1234", 42, 60_000, 7, 20, 2)


def simulation(*, gas=40_000, status="0x1", output="0x", logs=(), parent=BLOCK_HASH):
    return [{"parentHash": parent, "calls": [{
        "status": status, "returnData": output, "gasUsed": hex(gas), "logs": list(logs),
    }]}]


@pytest.mark.parametrize("dapp_supplies_list", [False, True])
@pytest.mark.parametrize("listed, same_head, expected", [
    (simulation(gas=39_900), True, True),
    (simulation(gas=40_000), True, False),
    (simulation(gas=40_100), True, False),
    (simulation(gas=39_900, status="0x0"), True, False),
    (simulation(gas=39_900, output="0x01"), True, False),
    (simulation(gas=39_900, logs=[{"address": TARGET, "topics": [], "data": "0x01"}]),
     True, False),
    (simulation(gas=39_900, parent=KEY), True, False),
    (simulation(gas=39_900), False, False),
])
def test_compares_charged_gas_and_execution_on_the_same_head(
    monkeypatch, listed, same_head, expected, dapp_supplies_list,
):
    call = CALL
    if dapp_supplies_list:
        request = parse_send_transaction_params([{
            **CALL.transaction(), "accessList": access_list.rpc_access_list(LIST),
        }], ETH.chain_id)
        call = access_list.AccessListCall.from_request(request)
        assert call is not None and call.requested_access_list == LIST
    heads = iter([HEAD, HEAD if same_head else {"number": "0x7b", "hash": KEY}])
    calls = []

    async def read(method, params):
        if method == "eth_getBlockByNumber":
            assert params == ["latest", False]
            return next(heads)
        payload, block = params
        assert block == HEAD["number"]
        if method == "eth_createAccessList":
            assert not dapp_supplies_list
            assert payload == CALL.transaction()
            return {"accessList": access_list.rpc_access_list(LIST), "gasUsed": "0x10"}
        assert method == "eth_simulateV1"
        assert payload["validation"] is True
        block_calls, = payload["blockStateCalls"]
        tx, = block_calls["calls"]
        calls.append(tx)
        return listed if "accessList" in tx else simulation()

    @asynccontextmanager
    async def open_rpc(url):
        assert url == ETH.rpc_url
        yield read

    monkeypatch.setattr(access_list, "retrying_read_rpc", open_rpc)
    result = access_list.estimate_access_list(ETH, call)
    assert calls == [CALL.transaction(), {
        **CALL.transaction(), "accessList": access_list.rpc_access_list(LIST),
    }]
    assert isinstance(result, access_list.AccessListEstimate) == expected
    if isinstance(result, access_list.AccessListEstimate):
        assert result.gas_used == 39_900
        assert result.gas_saved == 100
        assert result.access_list == LIST
        assert result.block_hash == BLOCK_HASH


def test_refresh_reuses_comparison_only_for_the_same_head_hash(monkeypatch):
    heads = iter([HEAD, {"number": HEAD["number"], "hash": KEY}])
    simulated = []

    async def read(method, params):
        if method == "eth_getBlockByNumber":
            return next(heads)
        assert method == "eth_createAccessList"
        simulated.append(True)
        return {"accessList": []}

    @asynccontextmanager
    async def open_rpc(url):
        yield read

    monkeypatch.setattr(access_list, "retrying_read_rpc", open_rpc)
    original = access_list.AccessListEstimate(LIST, (), BLOCK_HASH, 123, 0, 39_900, 100)
    refreshed = access_list.estimate_access_list(ETH, CALL, original)
    assert isinstance(refreshed, access_list.AccessListEstimate)
    assert refreshed.checked_at > original.checked_at
    assert refreshed.access_list == LIST
    assert not simulated
    assert access_list.estimate_access_list(ETH, CALL, refreshed) is access_list.AccessListSkip.NO_SAVINGS
    assert simulated == [True]


@pytest.mark.parametrize("result, reason", [
    ({"error": "execution reverted", "accessList": access_list.rpc_access_list(LIST)},
     access_list.AccessListSkip.UNAVAILABLE),
    ({"accessList": [{"address": TARGET, "storageKeys": ["0x01"]}]},
     access_list.AccessListSkip.UNAVAILABLE),
    ({"accessList": []}, access_list.AccessListSkip.NO_SAVINGS),
])
def test_skips_unusable_lists(monkeypatch, result, reason):
    async def read(method, params):
        if method == "eth_getBlockByNumber":
            return HEAD
        assert method == "eth_createAccessList"
        return result

    @asynccontextmanager
    async def open_rpc(url):
        yield read

    monkeypatch.setattr(access_list, "retrying_read_rpc", open_rpc)
    assert access_list.estimate_access_list(ETH, CALL) is reason


def test_access_list_is_signed_and_serialized_by_both_paths(monkeypatch):
    key = keys.PrivateKey(bytes.fromhex("01" * 32))
    account = Account.from_key(key.to_bytes())
    req = SigningRequest(
        ETH.chain_id, account.address, TARGET, data="0x1234", gas=50_000,
        nonce=3, max_fee_per_gas=2_000, max_priority_fee_per_gas=100,
        access_list=LIST,
    )
    unsigned = unsigned_eip1559_tx(req, ETH.chain_id)
    sig = key.sign_msg_hash(keccak(unsigned))
    signed = signed_eip1559_tx(req, ETH.chain_id, sig.v, sig.r, sig.s)
    monkeypatch.setattr(HotWalletSigner, "_load_priv", lambda *_: key.to_bytes())
    # The hot signer uses eth-account directly while device signers use the
    # unsigned and signed helpers. Their complete payloads must match.
    assert HotWalletSigner(None, None).sign(req, ETH) == signed
    assert Account.recover_transaction(signed) == account.address
    assert signed_tx_uses_access_list(signed.hex()) is True
    no_list = replace(req, access_list=())
    assert signed_tx_uses_access_list(HotWalletSigner(None, None).sign(no_list, ETH).hex()) is False
    assert signed_tx_uses_access_list("0xdead") is None
    decoded = TypedTransaction.from_bytes(HexBytes(signed)).as_dict()
    assert list(decoded["accessList"][0]["storageKeys"]) == [0]
    assert decoded["accessList"][0]["address"] == bytes.fromhex(COLD[2:])
    empty_list_tx = unsigned_eip1559_tx(replace(req, access_list=()), ETH.chain_id)
    wrong_sig = key.sign_msg_hash(keccak(empty_list_tx))
    with pytest.raises(SignerError, match="signature does not match"):
        signed_eip1559_tx(req, ETH.chain_id, wrong_sig.v, wrong_sig.r, wrong_sig.s)


def test_retries_transient_failures_with_exponential_full_jitter(monkeypatch):
    async_chain._ensure_async_imports()
    responses = iter([
        aiohttp.ClientConnectionError(),
        {"error": {"code": -32005, "message": "rate limit"}},
        {"result": "0x7b"},
        {"error": {"code": -32601, "message": "method not found"}},
    ])
    backoffs = []

    async def request_once(self, method, params):
        response = next(responses)
        if isinstance(response, Exception):
            raise response
        return response

    def jitter(low, high):
        backoffs.append((low, high))
        return 0

    monkeypatch.setattr(async_chain.AsyncHTTPProvider, "make_request", request_once)
    monkeypatch.setattr(retry, "random", SimpleNamespace(uniform=jitter))

    async def read():
        async with async_chain.retrying_read_rpc(ETH.rpc_url) as rpc:
            assert await rpc("eth_blockNumber", []) == "0x7b"
            with pytest.raises(ChainError, match="method not found") as exc:
                await rpc("eth_createAccessList", [])
            assert exc.value.code == -32601

    asyncio.run(read())
    assert backoffs == [(0, 0.1), (0, 0.2)]


def test_backoff_caps_full_jitter(monkeypatch):
    monkeypatch.setattr(retry, "random", SimpleNamespace(uniform=lambda lo, hi: (lo, hi)))
    assert list(islice(retry.exponential_backoff(0.25, 0.75), 5)) == [
        (0, 0.25), (0, 0.5), (0, 0.75), (0, 0.75), (0, 0.75),
    ]


def test_deadline_covers_access_list_and_both_simulations(monkeypatch):
    started = []
    closed = []

    async def read(method, params):
        if method == "eth_getBlockByNumber":
            return HEAD
        if method == "eth_createAccessList":
            return {"accessList": access_list.rpc_access_list(LIST)}
        tx, = params[0]["blockStateCalls"][0]["calls"]
        if "accessList" not in tx:
            return simulation()
        started.append(True)
        await asyncio.sleep(60)
        pytest.fail("the probe must cancel the stalled simulation")

    @asynccontextmanager
    async def open_rpc(url):
        try:
            yield read
        finally:
            closed.append(True)

    monkeypatch.setattr(access_list, "retrying_read_rpc", open_rpc)
    monkeypatch.setattr(access_list, "ACCESS_LIST_BUDGET_SECONDS", 0.05)
    assert access_list.estimate_access_list(ETH, CALL) is access_list.AccessListSkip.TIMEOUT
    assert started == closed == [True]


@pytest.mark.parametrize("dapp_supplies_list", [False, True])
@pytest.mark.parametrize("gas, output, expected", [
    (39_900, "0x", None),
    (40_000, "0x", access_list.AccessListSkip.TREZOR),
    (39_900, "0x01", access_list.AccessListSkip.DIFFERENT_EXECUTION),
])
def test_simulates_exact_trimmed_trezor_candidate(monkeypatch, dapp_supplies_list, gas, output, expected):
    addresses = tuple(f"0x{i:040x}" for i in range(0x100, 0x109))
    storage = tuple(f"0x{i:064x}" for i in range(9))
    large = ((TARGET, storage), (addresses[-1], storage)) + tuple((addr, ()) for addr in addresses[:-1])
    trimmed = ((addresses[-1], storage[:8]),) + tuple((addr, ()) for addr in addresses[:7])
    call = CALL._replace(trezor=True, requested_access_list=large if dapp_supplies_list else ())
    sent = []

    async def read(method, params):
        if method == "eth_getBlockByNumber":
            return HEAD
        if method == "eth_createAccessList":
            assert not dapp_supplies_list
            return {"accessList": access_list.rpc_access_list(large)}
        tx, = params[0]["blockStateCalls"][0]["calls"]
        if "accessList" not in tx:
            return simulation()
        sent.append(tx["accessList"])
        return simulation(gas=gas, output=output)

    @asynccontextmanager
    async def open_rpc(url):
        yield read

    monkeypatch.setattr(access_list, "retrying_read_rpc", open_rpc)
    result = access_list.estimate_access_list(ETH, call)
    assert sent == [access_list.rpc_access_list(trimmed)]
    if expected is None:
        assert isinstance(result, access_list.AccessListEstimate)
        assert result.access_list == trimmed
        assert result.trimmed
        assert result.gas_saved == 100
    else:
        assert result is expected


@pytest.mark.parametrize("supplied", [False, True])
@pytest.mark.parametrize("trezor", [False, True])
def test_prunes_warm_entries_before_comparing_wallet_calls(monkeypatch, supplied, trezor):
    miner = "0x" + "ab" * 20
    entries = ((SENDER, ()), (TARGET, (KEY,)), (miner, ()), (COLD, ()))
    call = CALL._replace(trezor=trezor, requested_access_list=entries if supplied else ())
    simulations = []

    async def read(method, params):
        if method == "eth_getBlockByNumber":
            return {**HEAD, "miner": miner.upper(), "baseFeePerGas": "0x16"}
        if method == "eth_createAccessList":
            assert not supplied
            assert params[0] == {**CALL.transaction(), "maxFeePerGas": "0x16"}
            return {"accessList": access_list.rpc_access_list(entries)}
        assert method == "eth_simulateV1"
        tx, = params[0]["blockStateCalls"][0]["calls"]
        simulations.append(tx)
        return simulation(gas=25_714 if "accessList" in tx else 25_814)

    @asynccontextmanager
    async def open_rpc(url):
        yield read

    monkeypatch.setattr(access_list, "retrying_read_rpc", open_rpc)
    result = access_list.estimate_access_list(ETH, call)
    expected = ((COLD, ()),)
    assert simulations == [CALL.transaction(), {
        **CALL.transaction(), "accessList": access_list.rpc_access_list(expected),
    }]
    assert isinstance(result, access_list.AccessListEstimate)
    assert result.access_list == expected
    assert result.gas_saved == 100
    assert not result.trimmed  # No Trezor limit was exceeded.


@pytest.mark.parametrize("count", [12, 13])
def test_warm_destination_break_even(monkeypatch, count):
    entries = ((TARGET, tuple(f"0x{i:064x}" for i in range(count))),)
    simulations = []

    async def read(method, params):
        if method == "eth_getBlockByNumber":
            return HEAD
        tx, = params[0]["blockStateCalls"][0]["calls"]
        simulations.append(tx)
        return simulation(gas=39_800 if "accessList" in tx else 40_000)

    @asynccontextmanager
    async def open_rpc(url):
        yield read

    monkeypatch.setattr(access_list, "retrying_read_rpc", open_rpc)
    result = access_list.estimate_access_list(ETH, CALL._replace(requested_access_list=entries))
    if count == 12:
        assert not simulations
        assert result is access_list.AccessListSkip.NO_SAVINGS
    else:
        assert isinstance(result, access_list.AccessListEstimate)
        assert result.access_list == entries
