"""Signing seam — ``Signer`` ABC + cross-thread ``SignerBridge``.

The ABC is the plug-point for future signing backends. Today the
only concrete signer is the Ledger one (Phase 2); a hot-wallet
signer can land later by implementing the same surface.

The bridge is the conduit between the aiohttp RPC handler (running
on a background asyncio loop) and the Qt UI thread:

    aiohttp coroutine
        ↓ submit_async(req)            (thread: qeth-rpc)
    bridge.request_received.emit       (Qt::AutoConnection → queued)
        ↓                              (thread: Qt main)
    MainWindow opens SignTransactionDialog
        ↓ user confirms / cancels / signs
    bridge.resolve(fut, hash)
        ↓                              (resumes aiohttp coroutine)
    aiohttp returns {"result": "0x…"}  (thread: qeth-rpc)

``concurrent.futures.Future`` is safe to set from any thread — it's
the natural type for this style of cross-thread waiting and
``asyncio.wrap_future`` adapts it to the awaiting side."""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from concurrent.futures import Future
from dataclasses import dataclass

from eth_utils import to_checksum_address

from PySide6.QtCore import QObject, QThread, Signal

from . import QULONGLONG
from .access_list import AccessList, parse_access_list, rpc_access_list
from .tron.client import TronClient, TronError, TronTransportError
from .tron.fees import build_tx
from .tron.tx import Contract as TronContract, TronTx, recover_signer, signed_transaction

log = logging.getLogger("qeth.signing")


class SignerError(Exception):
    """Signer-side failure (no matching key, user cancelled, dongle
    locked, etc.). The RPC handler surfaces this as a JSON-RPC error
    so the dapp gets a structured reject."""


@dataclass
class SigningRequest:
    """Normalised ``eth_sendTransaction`` params.

    All numeric fields are ``int`` (wei or gas units) or ``None``;
    the JSON-RPC layer converted from hex on the way in. The dialog
    fills in any ``None`` from the chain via ``GasSuggestionWorker``.
    """
    chain_id: int
    from_addr: str
    to_addr: str | None
    value_wei: int = 0
    data: str = "0x"
    gas: int | None = None
    max_fee_per_gas: int | None = None
    max_priority_fee_per_gas: int | None = None
    gas_price: int | None = None
    nonce: int | None = None
    # HTTP Origin / WS Origin of the caller — typically the dapp's
    # URL (https://app.uniswap.org), populated by the RPC handler
    # from the incoming request headers. ``None`` for locally
    # initiated requests (e.g. the user clicked Send in the UI).
    origin: str | None = None
    access_list: AccessList = ()
    # A dapp-supplied candidate stays separate from the list approved for signing.
    requested_access_list: AccessList = ()


def _hex_to_int(v) -> int | None:
    if v is None:
        return None
    if isinstance(v, int):
        return v
    s = str(v)
    return int(s, 16) if s.startswith("0x") else int(s)


def parse_send_transaction_params(
    params: list, chain_id: int, *, origin: str | None = None,
) -> SigningRequest:
    """Parse the dapp's ``eth_sendTransaction`` params list into a
    typed ``SigningRequest``. ``origin`` is the caller's HTTP /WS
    Origin header — set by the RPC handler, surfaced to the signing
    dialog so the user sees which site is requesting the tx."""
    if not params or not isinstance(params[0], dict):
        raise SignerError("eth_sendTransaction expects a single object parameter")
    p = params[0]
    if "from" not in p:
        raise SignerError("missing `from` in tx params")
    # Normalise to EIP-55 mixed case here so downstream code (web3.py
    # call sites, dialog display) never has to handle the lower-cased
    # form dapps tend to send. web3.py outright refuses non-checksum
    # addresses with a long error message.
    from_addr = to_checksum_address(p["from"])
    to_raw = p.get("to")
    to_addr = to_checksum_address(to_raw) if to_raw else None
    entries = p.get("accessList")
    try:
        access_list = parse_access_list(entries) if entries is not None else ()
    except ValueError as exc:
        raise SignerError(f"invalid accessList: {exc}") from exc
    return SigningRequest(
        chain_id=chain_id,
        from_addr=from_addr,
        to_addr=to_addr,
        value_wei=_hex_to_int(p.get("value")) or 0,
        data=p.get("data") or p.get("input") or "0x",
        gas=_hex_to_int(p.get("gas")),
        max_fee_per_gas=_hex_to_int(p.get("maxFeePerGas")),
        max_priority_fee_per_gas=_hex_to_int(p.get("maxPriorityFeePerGas")),
        gas_price=_hex_to_int(p.get("gasPrice")),
        nonce=_hex_to_int(p.get("nonce")),
        origin=origin,
        requested_access_list=access_list,
    )


# --- replacing a pending tx (speed up / cancel) --------------------------
#
# A node accepts a same-nonce replacement only when both fees are clearly
# higher (geth requires +10%). We floor the new fees at the originals ×
# 1.125; the dialog then raises them further to current network conditions
# and lets the user adjust. 9/8 with ceil division stays strictly above
# the +10% threshold even for small values.
_BUMP_NUM, _BUMP_DEN = 9, 8


def _bumped(value: int | None) -> int | None:
    if value is None:
        return None
    return -(-value * _BUMP_NUM // _BUMP_DEN)   # ceil(value × 9/8)


@dataclass
class OriginalFees:
    """Fee fields decoded from a signed raw tx."""
    max_fee_per_gas: int | None = None
    max_priority_fee_per_gas: int | None = None
    gas_price: int | None = None
    gas: int | None = None
    nonce: int | None = None


def signed_tx_uses_access_list(raw_signed: str | None) -> bool | None:
    """Read the access list from the signed envelope. None means unknown."""
    if not raw_signed:
        return None
    from hexbytes import HexBytes
    try:
        raw = HexBytes(raw_signed)
        if raw and raw[0] < 0x80:
            from eth_account.typed_transactions import TypedTransaction
            return bool(TypedTransaction.from_bytes(raw).as_dict().get("accessList"))
        decode_tx_fees(raw_signed)  # Check that this is a valid legacy envelope.
        return False
    except Exception:
        return None


def decode_tx_fees(raw_signed: str) -> OriginalFees:
    """Recover the fee/gas/nonce fields from a signed raw tx hex, so a
    replacement can be priced strictly above them. Handles typed
    (0x02 dynamic-fee, 0x01 access-list) and legacy txs."""
    from hexbytes import HexBytes
    raw = HexBytes(raw_signed)
    if raw and raw[0] in (1, 2):
        from eth_account.typed_transactions import TypedTransaction
        d = TypedTransaction.from_bytes(raw).as_dict()
        return OriginalFees(
            max_fee_per_gas=d.get("maxFeePerGas"),
            max_priority_fee_per_gas=d.get("maxPriorityFeePerGas"),
            gas_price=d.get("gasPrice"),
            gas=d.get("gas"), nonce=d.get("nonce"))
    import rlp
    from eth_account._utils.legacy_transactions import (
        Transaction as _LegacyTx,
    )
    d = rlp.decode(bytes(raw), _LegacyTx).as_dict()
    return OriginalFees(
        gas_price=d.get("gasPrice"), gas=d.get("gas"), nonce=d.get("nonce"))


@dataclass
class ReplacementFloor:
    """Minimum fees the replacement must beat (originals × 1.125). The
    dialog clamps the suggested fees up to these."""
    max_fee_per_gas: int | None = None
    max_priority_fee_per_gas: int | None = None
    gas_price: int | None = None


def build_replacement_request(
    *, from_addr: str, to_addr: str | None, value_wei: int, data: str,
    nonce: int, raw_signed: str, chain_id: int, cancel: bool = False,
) -> tuple[SigningRequest, ReplacementFloor]:
    """A SigningRequest replacing a pending tx at the SAME nonce, plus the
    fee floor the dialog must enforce. ``cancel`` → a 0-value self-send
    (21 000 gas), so the original tx never lands. The request's fees start
    at the floor; the dialog raises them to current conditions."""
    orig = decode_tx_fees(raw_signed)
    gas = orig.gas or 21_000
    if cancel:
        to_addr, value_wei, data, gas = from_addr, 0, "0x", 21_000
    floor = ReplacementFloor(
        max_fee_per_gas=_bumped(orig.max_fee_per_gas),
        max_priority_fee_per_gas=_bumped(orig.max_priority_fee_per_gas),
        gas_price=_bumped(orig.gas_price))
    req = SigningRequest(
        chain_id=chain_id, from_addr=from_addr, to_addr=to_addr,
        value_wei=value_wei, data=data or "0x", gas=gas, nonce=nonce,
        max_fee_per_gas=floor.max_fee_per_gas,
        max_priority_fee_per_gas=floor.max_priority_fee_per_gas,
        gas_price=floor.gas_price)
    return req, floor


@dataclass
class MessageSigningRequest:
    """``personal_sign`` request — sign a human-readable text or
    raw bytes prefixed with the EIP-191 personal-message tag
    (``\\x19Ethereum Signed Message:\\n<len>``).

    ``raw`` is the message bytes (NOT 0x-prefixed). The dialog
    can render it as UTF-8 when it decodes cleanly, else hex.
    """
    from_addr: str
    raw: bytes
    origin: str | None = None


@dataclass
class TypedDataSigningRequest:
    """``eth_signTypedData_v4`` request — EIP-712 structured data.

    ``typed_data`` is the parsed JSON object with ``domain``,
    ``types``, ``primaryType``, and ``message``. Dialog renders
    a tree of the message; signer uses ``encode_typed_data``
    + ``Account.sign_hash`` (hot wallet) or Ledger's typed-data
    flow (Ledger).
    """
    from_addr: str
    typed_data: dict
    origin: str | None = None


def typed_data_hashes(typed_data: dict) -> tuple[bytes, bytes]:
    """eth_account's domain and message hashes of an EIP-712 message — what
    qeth shows, and what a hardware wallet's signature must recover against."""
    try:
        from eth_account.messages import encode_typed_data
        signable = encode_typed_data(full_message=typed_data)
    except Exception as e:
        raise SignerError(f"failed to hash typed data: {e}") from e
    domain_hash, message_hash = signable.header, signable.body
    if len(domain_hash) != 32 or len(message_hash) != 32:
        raise SignerError(
            "encode_typed_data produced unexpected shape: "
            f"header={len(domain_hash)} body={len(message_hash)}")
    return domain_hash, message_hash


@dataclass
class TronSigningRequest:
    """A Tron transaction to sign: the fully assembled ``TronTx`` (qeth.tron),
    TaPoS reference included. The signature is over ``tx.txid()`` —
    sha256 of the exact ``raw_data`` bytes that get broadcast.

    Arriving over the bridge (``origin`` set by the RPC layer) it's a DAPP's
    transaction — built by its TronWeb, reviewed as-is, signed and handed
    back unbroadcast (the dapp broadcasts it)."""
    chain_id: int
    tx: TronTx
    origin: str | None = None

    @property
    def from_addr(self) -> str:
        return self.tx.owner


@dataclass
class TronMessageSigningRequest:
    """A TronWeb message signature (``qeth.tron.messages``): ``version`` 2 is
    ``signMessageV2`` (TIP-191), 1 the legacy ``trx.sign(hexString)``.
    ``raw`` is the message bytes; the digest is computed from them."""
    from_addr: str
    raw: bytes
    version: int = 2
    origin: str | None = None

    def digest(self) -> bytes:
        from .tron.messages import message_digest
        return message_digest(self.raw, self.version)


@dataclass
class TronTypedDataSigningRequest:
    """TronWeb ``_signTypedData(domain, types, message)`` — TIP-712. The RPC
    layer has already checked the domain pins the Tron chain
    (``check_domain_chain``)."""
    from_addr: str
    domain: dict
    types: dict
    message: dict
    origin: str | None = None

    def digest(self) -> bytes:
        from .tron.messages import typed_data_digest
        return typed_data_digest(self.domain, self.types, self.message)

    @property
    def typed_data(self) -> dict:
        """The EIP-712-shaped view the review dialog renders."""
        from .tron.messages import TypedDataEncoder, domain_types
        types = {k: v for k, v in self.types.items() if k != "EIP712Domain"}
        return {
            "types": {"EIP712Domain": domain_types(self.domain), **types},
            "primaryType": TypedDataEncoder(types).primary_type,
            "domain": self.domain,
            "message": self.message,
        }


def parse_personal_sign_params(
    params: list, *, origin: str | None = None,
) -> MessageSigningRequest:
    """Parse the dapp's ``personal_sign`` params into a typed
    request.

    EIP-191 wire shape: ``personal_sign(message, address)`` —
    yes, message FIRST in personal_sign, the opposite of
    ``eth_sign(address, message)``. Both message and address
    are hex-encoded. We accept either order by sniffing which
    arg looks like an address; lots of dapps in the wild get
    the order wrong.

    ``message`` may also arrive as a plain UTF-8 string with no
    ``0x`` prefix (some legacy paths); treat anything that isn't
    valid hex as the literal string."""
    if len(params) < 2:
        raise SignerError("personal_sign expects [message, address]")
    a, b = params[0], params[1]
    # Sniff which arg is the address.
    def _looks_like_addr(x) -> bool:
        return (isinstance(x, str) and x.startswith("0x")
                and len(x) == 42)
    if _looks_like_addr(a) and not _looks_like_addr(b):
        message_raw, addr = b, a
    else:
        message_raw, addr = a, b
    try:
        from_addr = to_checksum_address(addr)
    except Exception as e:
        raise SignerError(f"invalid signer address: {e}") from e
    raw = _decode_message_bytes(message_raw)
    return MessageSigningRequest(from_addr=from_addr, raw=raw, origin=origin)


def _decode_message_bytes(value) -> bytes:
    """``personal_sign`` messages arrive as hex (``0x...``) or as
    plain UTF-8 (legacy). Try hex first; fall back to UTF-8.
    Returns the raw bytes BEFORE the EIP-191 prefix is added."""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    s = str(value)
    if s.startswith("0x") or s.startswith("0X"):
        try:
            return bytes.fromhex(s[2:])
        except ValueError:
            pass
    return s.encode("utf-8")


def parse_typed_data_params(
    params: list, *, origin: str | None = None,
) -> TypedDataSigningRequest:
    """Parse the dapp's ``eth_signTypedData_v4`` params:
    ``[address, typedData]``. ``typedData`` may be a JSON string
    or an already-parsed object (some clients serialise; some
    don't — accept both)."""
    if len(params) < 2:
        raise SignerError(
            "eth_signTypedData_v4 expects [address, typedData]",
        )
    addr_raw, data_raw = params[0], params[1]
    try:
        from_addr = to_checksum_address(addr_raw)
    except Exception as e:
        raise SignerError(f"invalid signer address: {e}") from e
    if isinstance(data_raw, str):
        import json as _json
        try:
            typed = _json.loads(data_raw)
        except Exception as e:
            raise SignerError(f"typed data not valid JSON: {e}") from e
    else:
        typed = data_raw
    if not isinstance(typed, dict):
        raise SignerError("typed data must be an object")
    return TypedDataSigningRequest(
        from_addr=from_addr, typed_data=typed, origin=origin,
    )


def unsigned_eip1559_tx(req: SigningRequest, chain_id: int) -> bytes:
    """The EIP-2718 unsigned serialization a device signs:
    ``0x02 ‖ rlp([chainId, nonce, maxPriorityFeePerGas, maxFeePerGas, gasLimit,
    to, value, data, accessList])``; its keccak is the signing hash. What QR
    wallets and the Ledger app take."""
    import rlp
    from eth_utils import to_bytes
    if (req.gas is None or req.nonce is None
            or req.max_fee_per_gas is None
            or req.max_priority_fee_per_gas is None):
        raise SignerError("gas, nonce and EIP-1559 fees must be set before signing")
    return b"\x02" + rlp.encode([
        chain_id, req.nonce, req.max_priority_fee_per_gas, req.max_fee_per_gas,
        req.gas, to_bytes(hexstr=req.to_addr) if req.to_addr else b"",
        req.value_wei, to_bytes(hexstr=req.data or "0x"),
        [[to_bytes(hexstr=address), [to_bytes(hexstr=key) for key in keys]]
         for address, keys in req.access_list],
    ])


def unsigned_legacy_tx(req: SigningRequest, chain_id: int) -> bytes:
    """The EIP-155 unsigned legacy serialization
    ``rlp([nonce, gasPrice, gas, to, value, data, chainId, 0, 0])``; its keccak
    is the signing hash."""
    import rlp
    from eth_utils import to_bytes
    if req.nonce is None or req.gas is None or req.gas_price is None:
        raise SignerError("gas, nonce and gas price must be set before signing")
    return rlp.encode([
        req.nonce, req.gas_price, req.gas,
        to_bytes(hexstr=req.to_addr) if req.to_addr else b"",
        req.value_wei, to_bytes(hexstr=req.data or "0x"), chain_id, 0, 0,
    ])


def signed_eip1559_tx(
    req: SigningRequest, chain_id: int, v: int, r: int, s: int,
) -> bytes:
    """The raw EIP-2718 type-2 tx for ``req`` carrying a device's signature, for
    a signer that returns ``(v, r, s)`` rather than the encoded tx (QR, Trezor).
    ``v`` may come as the 0/1 y-parity or 27/28; both are normalised. eth-account's
    encoder yields bytes identical to a locally-signed tx."""
    from eth_account.typed_transactions import TypedTransaction
    from eth_utils import to_bytes
    raw = TypedTransaction.from_dict({
        "type": 2,
        "chainId": chain_id,
        "nonce": req.nonce,
        "maxPriorityFeePerGas": req.max_priority_fee_per_gas,
        "maxFeePerGas": req.max_fee_per_gas,
        "gas": req.gas,
        # eth-account rejects a non-checksummed recipient; qeth may hold one
        # lowercased. "" = contract creation.
        "to": to_checksum_address(req.to_addr) if req.to_addr else "",
        "value": req.value_wei,
        "data": to_bytes(hexstr=req.data or "0x"),
        "accessList": rpc_access_list(req.access_list),
        "v": v - 27 if v >= 27 else v,
        "r": r, "s": s,
    }).encode()
    if req.access_list:
        from eth_account import Account
        if Account.recover_transaction(raw).lower() != req.from_addr.lower():
            raise SignerError("The device signature does not match the transaction with its access list")
    return raw


def signed_legacy_tx(req: SigningRequest, v: int, r: int, s: int) -> bytes:
    """The raw legacy (pre-2718) tx ``rlp([nonce, gasPrice, gas, to, value,
    data, v, r, s])``. ``v`` must already carry the EIP-155 chain offset
    (``chain_id * 2 + 35/36``) — it's part of what was signed."""
    import rlp
    from eth_utils import to_bytes
    if req.nonce is None or req.gas is None or req.gas_price is None:
        raise SignerError("gas, nonce and gas price must be set before signing")
    return rlp.encode([
        req.nonce, req.gas_price, req.gas,
        to_bytes(hexstr=req.to_addr) if req.to_addr else b"",
        req.value_wei, to_bytes(hexstr=req.data or "0x"), v, r, s,
    ])


class Signer(ABC):
    """Backend that can produce a signed payload for a given
    request. Three flavours of request:

    - ``SigningRequest`` → signed-and-RLP-encoded transaction
      bytes, ready for ``eth_sendRawTransaction``.
    - ``MessageSigningRequest`` → ``personal_sign`` 65-byte
      ECDSA signature.
    - ``TypedDataSigningRequest`` → EIP-712 typed-data signature.

    ``can_sign`` lets the caller refuse up front when the
    ``from`` address has no known signer."""

    @abstractmethod
    def can_sign(self, address: str) -> bool:
        ...

    @abstractmethod
    def sign(self, req: SigningRequest, chain) -> bytes:
        """Return the raw bytes to hand to ``eth_sendRawTransaction``."""

    @abstractmethod
    def sign_message(self, req: MessageSigningRequest) -> bytes:
        """Return the 65-byte ``personal_sign`` signature for the
        EIP-191 prefixed message. No chain context — message
        signatures are chain-agnostic."""

    @abstractmethod
    def sign_typed_data(self, req: TypedDataSigningRequest) -> bytes:
        """Return the 65-byte EIP-712 signature."""

    def sign_tron(self, req: TronSigningRequest) -> bytes:
        """Return the 65-byte ``r‖s‖v`` signature (v = 27/28) over the Tron
        txid. Backends that can't sign Tron keep this default."""
        raise SignerError(f"{type(self).__name__} can't sign Tron transactions")

    def sign_tron_message(
        self, req: TronMessageSigningRequest | TronTypedDataSigningRequest,
    ) -> bytes:
        """Return the 65-byte ``r‖s‖v`` signature (v = 27/28) over
        ``req.digest()`` — a TronWeb message or TIP-712 typed data. Computed
        from the request, never a caller-supplied hash."""
        raise SignerError(
            "This wallet can't sign Tron messages or typed data in qeth — "
            "only transactions.")


class SignerBridge(QObject):
    """Cross-thread coordinator. Construct on the Qt main thread
    (parent it to MainWindow); pass to ``RpcServer`` so the aiohttp
    handler can hand requests off. The receiving slot in MainWindow
    opens the dialog and resolves the future when done."""

    # (request, future) — the slot connected to this signal must
    # eventually call bridge.resolve(future, hash) on success or
    # bridge.reject(future, exc) on cancel/error, otherwise the
    # awaiting RPC coroutine never resumes.
    request_received = Signal(object, object)
    # Fired from the RPC thread when a dapp adds a chain via
    # ``wallet_addEthereumChain``. The UI uses this to append the
    # new chain to the toolbar combo (and kick icon discovery)
    # without waiting for the user to restart. ``"qulonglong"``, not
    # ``int``: the id is dapp-supplied and real chains exceed qint32
    # (Palm = 11297108109) — Signal(int) would overflow at emit.
    chain_added = Signal(QULONGLONG)
    # (info, future) — a dapp asked to add a *new* network we don't
    # already know (``wallet_addEthereumChain``). The site supplies the
    # RPC URL, which qeth would then trust for every read / preview /
    # broadcast on that chain (for all apps, not just this one), so the
    # UI must ask the user before persisting it. Same cross-thread
    # pattern as ``request_received``: emit, await the future, which the
    # slot resolves True (approved) / False (declined). ``info`` is a
    # dict carrying chain_id / name / rpc_url / symbol / explorer /
    # origin for the confirmation dialog.
    chain_add_requested = Signal(object, object)

    async def submit_async(self, req) -> str:
        """Called from the aiohttp event loop. Emits the signal
        (cross-thread, queued onto the Qt main loop) and awaits the
        future. ``req`` is one of ``SigningRequest``,
        ``MessageSigningRequest``, or ``TypedDataSigningRequest`` —
        the slot dispatches by type. The future's resolved value
        is a 0x-prefixed hex string: a tx hash for ``SigningRequest``,
        a 65-byte signature for the message types. Raises
        ``SignerError`` on cancel / signing failure."""
        fut: Future = Future()
        self.request_received.emit(req, fut)
        try:
            return await asyncio.wrap_future(fut)
        except Exception as e:
            # asyncio.wrap_future will surface set_exception causes
            # directly; re-wrap unknowns as SignerError so callers
            # always see the same shape.
            if isinstance(e, SignerError):
                raise
            raise SignerError(str(e)) from e

    async def confirm_chain_async(self, info: dict) -> bool:
        """Called from the aiohttp loop when a dapp wants to add a
        network qeth doesn't know yet. Emits ``chain_add_requested``
        (queued onto the Qt main loop) and awaits the user's decision.
        Returns True to add, False to decline. A rejected future (the
        dialog torn down without an answer) counts as a decline — a
        site must never get a chain added by *failing* to answer."""
        fut: Future = Future()
        self.chain_add_requested.emit(info, fut)
        try:
            return bool(await asyncio.wrap_future(fut))
        except Exception:
            return False

    def resolve(self, fut: Future, tx_hash: str) -> None:
        if not fut.done():
            fut.set_result(tx_hash)

    def resolve_chain(self, fut: Future, approved: bool) -> None:
        """Deliver the user's add-network decision to the awaiting
        ``confirm_chain_async``. Separate from ``resolve`` (which carries
        a hex string) so the bool result stays well-typed."""
        if not fut.done():
            fut.set_result(approved)

    def reject(self, fut: Future, error: Exception) -> None:
        if not fut.done():
            fut.set_exception(error)


def explain_rpc_error(e: Exception) -> str:
    """Best-effort extract a human-readable message from an
    upstream JSON-RPC error. web3.py 7's ``Web3RPCError`` carries
    the parsed dict on ``.rpc_response``; some other paths bubble
    the dict's ``repr()`` as the exception text. Either way the
    ``{message}`` field is what we want to show — the raw repr
    (``"{'message': '…', 'code': -32000}"``) is what the user
    complained about."""
    try:
        from web3.exceptions import Web3RPCError
        if isinstance(e, Web3RPCError):
            resp = getattr(e, "rpc_response", None)
            if isinstance(resp, dict):
                err = resp.get("error")
                if isinstance(err, dict) and err.get("message"):
                    return str(err["message"])
    except ImportError:
        pass
    text = str(e)
    # Some web3 versions stringify the response as a Python dict
    # literal rather than wrapping in Web3RPCError — recover the
    # message via ast.literal_eval rather than regex.
    if text.startswith("{") and "'message'" in text:
        import ast
        try:
            data = ast.literal_eval(text)
            if isinstance(data, dict) and data.get("message"):
                return str(data["message"])
        except (ValueError, SyntaxError):
            pass
    return text


def _is_node_rejection(e: Exception) -> bool:
    """Did the node actually answer with an error (vs a transport
    failure where the tx may or may not have reached a mempool)?
    A rejection means these exact signed bytes were validated and
    refused — re-pushing them can't help, the user must re-price.
    Anything else is ambiguous: the request may have been accepted
    with the ack lost, so the tx is worth re-broadcasting."""
    try:
        from web3.exceptions import Web3RPCError
        if isinstance(e, Web3RPCError):
            return True
    except ImportError:
        pass
    # Some web3 versions stringify the RPC error response as a dict
    # literal instead of wrapping it (see explain_rpc_error).
    text = str(e)
    return text.startswith("{") and "'message'" in text


class SignAndBroadcastWorker(QThread):
    """Off-main-thread orchestrator: ``signer.sign(req, chain)`` ->
    ``EthClient(chain).send_raw_transaction(...)`` -> emit the tx
    hash. Signing on a Ledger blocks for several seconds while the
    user confirms on the device; the worker keeps the UI responsive
    in the meantime."""

    # (tx hash 0x-prefixed, raw signed hex, first push reached the node).
    # first_push_ok=False means the broadcast call failed at the transport
    # level — the tx is still recorded as pending (its hash is just the
    # keccak of the signed bytes) and the PendingTxWatcher keeps
    # re-broadcasting it, whatever account is selected meanwhile.
    broadcast = Signal(str, object, bool)
    failed = Signal(str)              # human-readable reason

    def __init__(self, signer: Signer, req: SigningRequest, chain,
                 parent=None):
        super().__init__(parent)
        self._signer = signer
        self._req = req
        self._chain = chain

    def run(self) -> None:
        try:
            raw = self._signer.sign(self._req, self._chain)
        except SignerError as e:
            self.failed.emit(str(e))
            return
        except Exception as e:
            log.exception("signer raised unexpectedly")
            self.failed.emit(f"Signing failed: {e}")
            return
        # Keep the raw signed bytes so the pending-tx watcher can
        # re-broadcast if the RPC silently drops the tx. Normalise to a
        # 0x-hex string for storage.
        if isinstance(raw, str):
            raw_hex = raw if raw.startswith("0x") else "0x" + raw
        else:
            raw_hex = "0x" + bytes(raw).hex()
        first_push_ok = True
        try:
            # Import lazily so the test suite can patch EthClient at
            # module level without the cross-import dance.
            from .chain import EthClient
            client = EthClient(self._chain)
            tx_hash = client.send_raw_transaction(raw)
        except Exception as e:
            if _is_node_rejection(e):
                log.exception("broadcast failed")
                self.failed.emit(f"Broadcast failed: {explain_rpc_error(e)}")
                return
            # Transport failure — the node may have accepted the tx and
            # we lost the ack, or never received it at all. Either way the
            # signed bytes must not be dropped on the floor: compute the
            # hash locally and record the tx as pending so the watcher
            # keeps re-broadcasting it (idempotent, capped) — including
            # after the user switches to a different account.
            log.warning("first broadcast push failed (%s) — recording the "
                        "tx as pending for watcher re-broadcast", e)
            from eth_utils import keccak
            tx_hash = "0x" + keccak(bytes.fromhex(raw_hex[2:])).hex()
            first_push_ok = False
        self.broadcast.emit(tx_hash, raw_hex, first_push_ok)


class TronSignAndBroadcastWorker(QThread):
    """Tron's counterpart of ``SignAndBroadcastWorker``: assemble the
    transaction with a fresh TaPoS reference (so a long review or a slow
    device confirmation can't let it expire), sign, check the signature
    recovers to the sender, broadcast.

    The txid is sha256 of the raw_data, known before broadcast — so a
    transport failure still records the transaction as pending (the watcher
    re-broadcasts it until its expiration), exactly like the EVM path."""

    # (txid 0x-prefixed, signed Transaction hex 0x-prefixed, first push
    # reached a node) — the same shape as SignAndBroadcastWorker.broadcast.
    broadcast = Signal(str, object, bool)
    failed = Signal(str)
    # The assembled request, emitted before signing — the pending row needs
    # its expiration and decoded contract.
    built = Signal(object)

    def __init__(self, signer: Signer, contract: TronContract, chain, *,
                 fee_limit: int = 0, parent=None):
        super().__init__(parent)
        self._signer = signer
        self._contract = contract
        self._chain = chain
        self._fee_limit = fee_limit

    def run(self) -> None:
        try:
            client = TronClient(self._chain)
            tx = build_tx(client, self._contract, fee_limit=self._fee_limit)
        except TronError as e:
            self.failed.emit(f"Couldn't prepare the transaction: {e}")
            return
        req = TronSigningRequest(chain_id=self._chain.chain_id, tx=tx)
        self.built.emit(req)
        try:
            sig = self._signer.sign_tron(req)
        except SignerError as e:
            self.failed.emit(str(e))
            return
        except Exception as e:
            log.exception("tron signer raised unexpectedly")
            self.failed.emit(f"Signing failed: {e}")
            return
        tx_id = tx.txid()
        try:
            signer_addr = recover_signer(tx_id, sig)
        except Exception as e:
            self.failed.emit(f"The signer returned an invalid signature: {e}")
            return
        if signer_addr.lower() != tx.owner.lower():
            # A device holding a different key, or signing different bytes,
            # yields a valid-looking signature from the wrong account.
            self.failed.emit(
                "The signature doesn't match the sending account — nothing "
                "was broadcast.")
            return
        signed = signed_transaction(tx.raw_data(), [sig])
        first_push_ok = True
        try:
            client.broadcast(signed)
        except TronTransportError as e:
            log.warning("first tron broadcast push failed (%s) — recording "
                        "the tx as pending for watcher re-broadcast", e)
            first_push_ok = False
        except TronError as e:
            self.failed.emit(f"Broadcast failed: {e}")
            return
        self.broadcast.emit("0x" + tx_id.hex(), "0x" + signed.hex(), first_push_ok)


class SignMessageWorker(QThread):
    """Off-main-thread orchestrator for personal_sign and
    eth_signTypedData_v4. Hot wallets call scrypt + Account.sign_*
    here (slow), Ledger calls block waiting for the user to confirm
    on the device — either way the work must not block the UI.

    Accepts either a ``MessageSigningRequest`` (personal_sign) or
    a ``TypedDataSigningRequest`` (EIP-712); dispatches to the
    matching signer method. The emitted signature is a 0x-prefixed
    65-byte hex string ready to hand back to the dapp."""

    signed = Signal(str)      # 0x-prefixed signature hex
    failed = Signal(str)      # human-readable reason

    def __init__(self, signer: Signer, req, parent=None):
        super().__init__(parent)
        self._signer = signer
        self._req = req

    def run(self) -> None:
        try:
            if isinstance(self._req, MessageSigningRequest):
                raw = self._signer.sign_message(self._req)
            elif isinstance(self._req, TypedDataSigningRequest):
                raw = self._signer.sign_typed_data(self._req)
            elif isinstance(self._req, (TronMessageSigningRequest,
                                        TronTypedDataSigningRequest)):
                raw = self._signer.sign_tron_message(self._req)
                # Same check as a Tron transaction: a signature from any other
                # key would be handed to the dapp as ours.
                if (isinstance(raw, (bytes, bytearray)) and len(raw) == 65
                        and recover_signer(self._req.digest(), bytes(raw)).lower()
                        != self._req.from_addr.lower()):
                    raise SignerError(
                        "The signature doesn't match the signing account")
            else:
                raise SignerError(
                    f"unsupported request type {type(self._req).__name__}"
                )
        except SignerError as e:
            self.failed.emit(str(e))
            return
        except Exception as e:
            log.exception("message signer raised unexpectedly")
            self.failed.emit(f"Signing failed: {e}")
            return
        if not isinstance(raw, (bytes, bytearray)) or len(raw) != 65:
            self.failed.emit(
                f"unexpected signature shape: {type(raw).__name__} "
                f"len={len(raw) if isinstance(raw, (bytes, bytearray)) else '?'}",
            )
            return
        self.signed.emit("0x" + bytes(raw).hex())


class TronSignWorker(QThread):
    """Sign a DAPP's Tron transaction (``TronSigningRequest`` from the bridge)
    and hand the signature back — no TaPoS refresh, no broadcast: the bytes
    are the dapp's, and the dapp broadcasts them. The signature is checked to
    recover to the owner, like every Tron signature qeth produces."""

    signed = Signal(str)      # 65-byte r‖s‖v (v = 27/28), plain hex
    failed = Signal(str)

    def __init__(self, signer: Signer, req: TronSigningRequest, parent=None):
        super().__init__(parent)
        self._signer = signer
        self._req = req

    def run(self) -> None:
        try:
            sig = self._signer.sign_tron(self._req)
        except SignerError as e:
            self.failed.emit(str(e))
            return
        except Exception as e:
            log.exception("tron signer raised unexpectedly")
            self.failed.emit(f"Signing failed: {e}")
            return
        try:
            signer_addr = recover_signer(self._req.tx.txid(), sig)
        except Exception as e:
            self.failed.emit(f"The signer returned an invalid signature: {e}")
            return
        if signer_addr.lower() != self._req.from_addr.lower():
            self.failed.emit("The signature doesn't match the sending account.")
            return
        self.signed.emit(bytes(sig).hex())
