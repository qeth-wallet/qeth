"""Best-effort fee comparison for a dapp-supplied or generated access list."""

import asyncio
from collections.abc import Iterable, Mapping
import logging
from time import monotonic
from typing import TYPE_CHECKING, NamedTuple

from eth_utils import is_hex, is_hex_address, to_checksum_address

from .async_chain import retrying_read_rpc
from .chains import Chain

if TYPE_CHECKING:
    from .signing import SigningRequest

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


class AccessListCall(NamedTuple):
    sender: str
    recipient: str
    data: str
    value: int
    gas: int
    nonce: int
    fee_cap: int
    tip: int
    requested_access_list: AccessList = ()

    @classmethod
    def from_request(cls, req: "SigningRequest") -> "AccessListCall | None":
        if (not req.to_addr or not req.gas or req.nonce is None
                or not req.max_fee_per_gas or req.max_priority_fee_per_gas is None):
            return None
        return cls(req.from_addr, req.to_addr, req.data or "0x", req.value_wei,
                   req.gas, req.nonce, req.max_fee_per_gas, req.max_priority_fee_per_gas,
                   req.requested_access_list)

    def transaction(self) -> dict:
        return {"from": self.sender, "to": self.recipient, "data": self.data,
                "value": hex(self.value), "gas": hex(self.gas), "nonce": hex(self.nonce),
                "maxFeePerGas": hex(self.fee_cap), "maxPriorityFeePerGas": hex(self.tip)}


EventLogs = tuple[tuple[str, tuple[str, ...], str], ...]


def event_logs(logs: Iterable[dict]) -> EventLogs:
    """Compare events without simulated block or transaction metadata."""
    def lower_hex(value: str | bytes) -> str:
        return value.lower().removeprefix("0x") if isinstance(value, str) else bytes(value).hex()

    return tuple((lower_hex(entry["address"]),
                  tuple(lower_hex(topic) for topic in entry["topics"]),
                  lower_hex(entry["data"])) for entry in logs)


class AccessListEstimate(NamedTuple):
    access_list: AccessList
    logs: EventLogs
    block_hash: str
    block_number: int
    checked_at: float


class _Simulation(NamedTuple):
    gas: int
    output: str
    logs: EventLogs

    @classmethod
    def from_response(cls, blocks: list) -> "_Simulation | None":
        # Each simulation sends one call in a new block.
        block, = blocks
        call, = block["calls"]
        if call["status"] not in ("0x1", "0x01", 1):
            return None
        return cls(int(call["gasUsed"], 16), call["returnData"].lower(),
                   event_logs(call["logs"]))


def parse_access_list(entries: object) -> AccessList:
    """Validate RPC access-list entries and preserve their order and multiplicity."""
    if not isinstance(entries, (list, tuple)):
        raise ValueError("expected an access-list array")
    parsed = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise ValueError("expected an access-list entry object")
        addr, keys = entry.get("address"), entry.get("storageKeys")
        if (not isinstance(addr, str) or not is_hex_address(addr)
                or not isinstance(keys, (list, tuple))
                or any(not isinstance(k, str) or len(k) != 66
                       or not k.startswith("0x") or not is_hex(k) for k in keys)):
            raise ValueError("entries need an address and an array of 32-byte storage keys")
        parsed.append((to_checksum_address(addr), tuple(keys)))
    return tuple(parsed)


# Leave room for worker cleanup under the window's five-second join budget.
ACCESS_LIST_BUDGET_SECONDS = 3.5


async def _compare_access_list(
    chain: Chain, call: AccessListCall, previous: AccessListEstimate | None,
) -> AccessListEstimate | None:
    async with retrying_read_rpc(chain.rpc_url) as read:
        head = await read("eth_getBlockByNumber", ["latest", False])
        block, block_hash = head["number"], head["hash"]
        if previous is not None and previous.block_hash == block_hash:
            return previous._replace(checked_at=monotonic())
        tx = call.transaction()
        access_list = call.requested_access_list
        if not access_list:
            result = await read("eth_createAccessList", [tx, block])
            if not isinstance(result, Mapping) or result.get("error"):
                return None
            access_list = parse_access_list(result.get("accessList"))
            if not access_list:
                return None

        async def simulate(transaction: dict) -> _Simulation | None:
            blocks = await read("eth_simulateV1", [{
                "blockStateCalls": [{"calls": [transaction]}],
                "traceTransfers": False,
                "validation": True,
            }, block])
            if blocks[0]["parentHash"] != block_hash:
                return None
            return _Simulation.from_response(blocks)

        # Separate simulations keep both variants on the same pre-state.
        plain, listed = await asyncio.gather(
            simulate(tx), simulate({**tx, "accessList": rpc_access_list(access_list)}),
            return_exceptions=True,
        )
        if (not isinstance(plain, _Simulation) or not isinstance(listed, _Simulation)
                or not 0 < listed.gas < plain.gas
                or (listed.output, listed.logs) != (plain.output, plain.logs)):
            return None
        current = await read("eth_getBlockByNumber", ["latest", False])
        if current["hash"] == block_hash:
            return AccessListEstimate(access_list, listed.logs, block_hash, int(block, 16), monotonic())
    return None


def estimate_access_list(
    chain: Chain, call: AccessListCall, previous: AccessListEstimate | None = None,
) -> AccessListEstimate | None:
    """Run the optional probe with one deadline for requests and retries."""
    # Close the private worker loop without waiting on a stalled system DNS
    # lookup in its executor. wait_for cancels the coroutine and closes HTTP.
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(asyncio.wait_for(
            _compare_access_list(chain, call, previous),
            timeout=ACCESS_LIST_BUDGET_SECONDS,
        ))
    except Exception as exc:
        log.debug("Optional access-list check failed (%s)", type(exc).__name__)
        return None
    finally:
        loop.close()
