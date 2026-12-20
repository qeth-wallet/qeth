"""Access-list selection, fee comparison and signed payload coverage."""

from dataclasses import replace

import pytest
from eth_account import Account
from eth_account.typed_transactions import TypedTransaction
from eth_keys import keys
from eth_utils import keccak
from hexbytes import HexBytes

from qeth import access_list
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

    class Client:
        def __init__(self, chain, *, timeout):
            assert chain.rpc_url == ETH.rpc_url
            assert not chain.fallback_rpcs

        def get_block_number(self):
            return 123

        def rpc(self, method, params):
            assert method == "eth_createAccessList"
            assert params == [{
                "from": SENDER, "to": TARGET, "data": "0x1234", "value": "0x2a",
            }, "0x7b"]
            return {"accessList": access_list.rpc_access_list(LIST), "gasUsed": "0x10"}

        def estimate_gas(self, tx, *, block):
            assert block == "0x7b"
            estimates.append(tx)
            if "accessList" not in tx:
                return 40_000
            if listed_gas is None:
                raise RuntimeError("simulation reverted")
            return listed_gas

    monkeypatch.setattr(access_list, "EthClient", Client)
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
    class Client:
        def __init__(self, chain, *, timeout):
            pass

        def get_block_number(self):
            return 123

        def rpc(self, method, params):
            return result

    monkeypatch.setattr(access_list, "EthClient", Client)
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
