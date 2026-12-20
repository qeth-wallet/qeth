"""Access-list selection, fee comparison and signed payload coverage."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import aiohttp

import pytest
from eth_account import Account
from eth_account.typed_transactions import TypedTransaction
from eth_keys import keys
from eth_utils import keccak
from hexbytes import HexBytes

from qeth import access_list, async_chain
from qeth.chain import ChainError
from qeth.chains import DEFAULT_CHAINS
from qeth.hot_wallet import HotWalletSigner
from qeth.signing import (
    SignerError, SigningRequest, signed_eip1559_tx, unsigned_eip1559_tx,
)

ETH = DEFAULT_CHAINS[0]
SENDER = "0x0000000000000000000000000000000000001234"
TARGET = "0x0000000000000000000000000000000000005678"
KEY = "0x" + "00" * 32
LIST = ((TARGET, (KEY,)),)


@pytest.mark.parametrize("listed_gas", [39_900, 40_000, 40_100, None])
def test_compares_both_estimates_at_the_same_block(monkeypatch, listed_gas):
    estimates = []

    async def read(method, params):
        if method == "eth_blockNumber":
            return "0x7b"
        tx, block = params
        assert block == "0x7b"
        if method == "eth_createAccessList":
            assert tx == {
                "from": SENDER, "to": TARGET, "data": "0x1234", "value": "0x2a",
            }
            return {"accessList": access_list.rpc_access_list(LIST), "gasUsed": "0x10"}
        assert method == "eth_estimateGas"
        estimates.append(tx)
        if "accessList" not in tx:
            return hex(40_000)
        if listed_gas is None:
            raise RuntimeError("simulation reverted")
        return hex(listed_gas)

    @asynccontextmanager
    async def open_rpc(url):
        assert url == ETH.rpc_url
        yield read

    monkeypatch.setattr(access_list, "retrying_read_rpc", open_rpc)
    result = access_list.estimate_access_list(ETH, SENDER, TARGET, "0x1234", 42)
    assert estimates[1] == {
        **estimates[0], "accessList": access_list.rpc_access_list(LIST),
    }
    if listed_gas == 39_900:
        assert result == access_list.AccessListEstimate(LIST, listed_gas)
    else:
        assert result is None


@pytest.mark.parametrize("result", [
    {"error": "execution reverted", "accessList": access_list.rpc_access_list(LIST)},
    {"accessList": [{"address": TARGET, "storageKeys": ["0x01"]}]},
    {"accessList": []},
])
def test_skips_unusable_lists(monkeypatch, result):
    async def read(method, params):
        if method == "eth_blockNumber":
            return "0x7b"
        assert method == "eth_createAccessList"
        return result

    @asynccontextmanager
    async def open_rpc(url):
        yield read

    monkeypatch.setattr(access_list, "retrying_read_rpc", open_rpc)
    assert access_list.estimate_access_list(ETH, SENDER, TARGET, "0x1234", 42) is None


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
    decoded = TypedTransaction.from_bytes(HexBytes(signed)).as_dict()
    assert list(decoded["accessList"][0]["storageKeys"]) == [0]
    assert decoded["accessList"][0]["address"] == bytes.fromhex(TARGET[2:])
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
    monkeypatch.setattr(async_chain, "random", SimpleNamespace(uniform=jitter))

    async def read():
        async with async_chain.retrying_read_rpc(ETH.rpc_url) as rpc:
            assert await rpc("eth_blockNumber", []) == "0x7b"
            with pytest.raises(ChainError, match="method not found") as exc:
                await rpc("eth_createAccessList", [])
            assert exc.value.code == -32601

    asyncio.run(read())
    assert backoffs == [(0, 0.1), (0, 0.2)]


def test_deadline_covers_access_list_and_both_estimates(monkeypatch):
    started = []
    closed = []

    async def read(method, params):
        if method == "eth_blockNumber":
            return "0x7b"
        if method == "eth_createAccessList":
            return {"accessList": access_list.rpc_access_list(LIST)}
        if "accessList" not in params[0]:
            return hex(40_000)
        started.append(True)
        await asyncio.sleep(60)
        pytest.fail("the probe must cancel the stalled estimate")

    @asynccontextmanager
    async def open_rpc(url):
        try:
            yield read
        finally:
            closed.append(True)

    monkeypatch.setattr(access_list, "retrying_read_rpc", open_rpc)
    monkeypatch.setattr(access_list, "_PROBE_BUDGET_SECONDS", 0.05)
    assert access_list.estimate_access_list(ETH, SENDER, TARGET, "0x1234", 42) is None
    assert started == closed == [True]
