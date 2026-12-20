"""Best-effort fee comparison for an automatically generated access list."""

import asyncio
from collections.abc import Mapping
import logging
from typing import NamedTuple

from eth_utils import is_hex, is_hex_address, to_checksum_address

from .async_chain import retrying_read_rpc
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


# Leave room for worker cleanup under the window's five-second join budget.
_PROBE_BUDGET_SECONDS = 3.5


async def _compare_access_list(
    chain: Chain, from_addr: str, to_addr: str, data: str, value: int,
) -> AccessListEstimate | None:
    async with retrying_read_rpc(chain.rpc_url) as read:
        block = await read("eth_blockNumber", [])
        tx = {"from": from_addr, "to": to_addr, "data": data, "value": hex(value)}
        access_list = _parse_access_list(await read("eth_createAccessList", [tx, block]))
        if not access_list:
            return None
        plain_gas = int(await read("eth_estimateGas", [tx, block]), 16)
        listed_gas = int(await read(
            "eth_estimateGas", [{**tx, "accessList": rpc_access_list(access_list)}, block]), 16)
        if 0 < listed_gas < plain_gas:
            return AccessListEstimate(access_list, listed_gas)
    return None


def estimate_access_list(
    chain: Chain, from_addr: str, to_addr: str, data: str, value: int,
) -> AccessListEstimate | None:
    """Run the optional probe with one deadline for requests and retries."""
    # Close the private worker loop without waiting on a stalled system DNS
    # lookup in its executor. wait_for cancels the coroutine and closes HTTP.
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(asyncio.wait_for(
            _compare_access_list(chain, from_addr, to_addr, data, value),
            timeout=_PROBE_BUDGET_SECONDS,
        ))
    except Exception as exc:
        log.debug("Optional access-list check failed (%s)", type(exc).__name__)
        return None
    finally:
        loop.close()
