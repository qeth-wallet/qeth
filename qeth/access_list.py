"""Best-effort fee comparison for an automatically generated access list."""

from collections.abc import Mapping
from dataclasses import replace
import logging
from typing import NamedTuple

from eth_utils import is_hex, is_hex_address, to_checksum_address

from .chain import EthClient
from .chains import Chain

AccessList = tuple[tuple[str, tuple[str, ...]], ...]

log = logging.getLogger(__name__)

# Ethereum (including testnets), BNB Smart Chain, Gnosis and Polygon PoS.
# These networks charge gas times gas price. Rollups can charge separately
# for serialized bytes, so an execution gas comparison cannot prove savings.
_EXECUTION_FEE_CHAINS = frozenset({1, 56, 100, 137, 560048, 11155111})


def supports_access_list_check(chain: Chain) -> bool:
    return chain.is_evm and chain.eip1559 and chain.chain_id in _EXECUTION_FEE_CHAINS


def rpc_access_list(access_list: AccessList) -> list[dict]:
    return [{"address": address, "storageKeys": list(keys)}
            for address, keys in access_list]


class AccessListEstimate(NamedTuple):
    access_list: AccessList
    gas: int


def _parse_access_list(result: object) -> AccessList:
    if not isinstance(result, Mapping) or result.get("error"):
        return ()
    entries = result.get("accessList")
    if not isinstance(entries, (list, tuple)):
        return ()
    parsed = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            return ()
        addr, keys = entry.get("address"), entry.get("storageKeys")
        if (not isinstance(addr, str) or not is_hex_address(addr)
                or not isinstance(keys, (list, tuple))
                or any(not isinstance(k, str) or len(k) != 66
                       or not k.startswith("0x") or not is_hex(k) for k in keys)):
            return ()
        parsed.append((to_checksum_address(addr), tuple(keys)))
    return tuple(parsed)


def estimate_access_list(
    chain: Chain, from_addr: str, to_addr: str, data: str, value: int,
) -> AccessListEstimate | None:
    """Compare like-for-like estimates. Any failure leaves the original tx."""
    try:
        # Keep all calls on the same RPC and at the same block. The optional
        # probe skips provider failover and uses a shorter timeout.
        client = EthClient(replace(chain, fallback_rpcs=()), timeout=2.0)
        block = hex(client.get_block_number())
        tx = {"from": from_addr, "to": to_addr, "data": data, "value": hex(value)}
        access_list = _parse_access_list(client.rpc("eth_createAccessList", [tx, block]))
        if not access_list:
            return None
        plain_gas = client.estimate_gas(tx, block=block)
        listed_gas = client.estimate_gas(
            {**tx, "accessList": rpc_access_list(access_list)}, block=block)
        if 0 < listed_gas < plain_gas:
            return AccessListEstimate(access_list, listed_gas)
    except Exception as exc:
        log.debug("Optional access-list check failed (%s)", type(exc).__name__)
    return None
