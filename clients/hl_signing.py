"""
Hand-rolled Hyperliquid signing primitives (no hyperliquid-python-sdk).

Implements the documented L1-action signing scheme:
  msgpack(action) + nonce(8B BE) + vault_flag(+addr) [+ expires_after] -> keccak256
  -> EIP-712 "Agent" {source, connectionId} on domain {name:"Exchange",
     version:"1", chainId:1337, verifyingContract:0x0} -> secp256k1 sign.

Only eth_account/eth_utils/msgpack are used — these are crypto primitives
(the analogue of hmac/base64 for OKX), not the Hyperliquid SDK.

Reference: https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api
Tested against eth-account 0.13.x (encode_typed_data + Account.sign_message).
"""
from __future__ import annotations

from decimal import Decimal

import msgpack
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak, to_hex

ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"

# EIP-712 type schema shared by all L1 actions.
_EIP712_DOMAIN_TYPE = [
    {"name": "name", "type": "string"},
    {"name": "version", "type": "string"},
    {"name": "chainId", "type": "uint256"},
    {"name": "verifyingContract", "type": "address"},
]
_AGENT_TYPE = [
    {"name": "source", "type": "string"},
    {"name": "connectionId", "type": "bytes32"},
]


def address_to_bytes(address: str) -> bytes:
    return bytes.fromhex(address[2:] if address.startswith("0x") else address)


def action_hash(action, vault_address, nonce: int, expires_after: int | None = None) -> bytes:
    """keccak256 of the canonical action encoding (the "connectionId")."""
    data = msgpack.packb(action)
    data += nonce.to_bytes(8, "big")
    if vault_address is None:
        data += b"\x00"
    else:
        data += b"\x01"
        data += address_to_bytes(vault_address)
    if expires_after is not None:
        data += b"\x00"
        data += expires_after.to_bytes(8, "big")
    return keccak(data)


def construct_phantom_agent(hash_bytes: bytes, is_mainnet: bool) -> dict:
    return {"source": "a" if is_mainnet else "b", "connectionId": hash_bytes}


def _l1_typed_data(phantom_agent: dict) -> dict:
    return {
        "domain": {
            "name": "Exchange",
            "version": "1",
            "chainId": 1337,
            "verifyingContract": ZERO_ADDRESS,
        },
        "types": {
            "EIP712Domain": _EIP712_DOMAIN_TYPE,
            "Agent": _AGENT_TYPE,
        },
        "primaryType": "Agent",
        "message": phantom_agent,
    }


def sign_l1_action(wallet, action, vault_address, nonce: int, is_mainnet: bool,
                   expires_after: int | None = None) -> dict:
    """Sign an L1 action; returns the {r, s, v} dict Hyperliquid expects."""
    h = action_hash(action, vault_address, nonce, expires_after)
    phantom_agent = construct_phantom_agent(h, is_mainnet)
    typed = _l1_typed_data(phantom_agent)
    encoded = encode_typed_data(full_message=typed)
    signed = Account.sign_message(encoded, wallet.key)
    return {"r": to_hex(signed.r), "s": to_hex(signed.s), "v": signed.v}


def float_to_wire(x: float) -> str:
    """HL wire format for px/sz: 8-dp string, no trailing zeros, no rounding loss.

    Mirrors the SDK exactly so signed payloads match server-side parsing.
    Raises (no silent fallback) if the value can't be represented at 8 dp.
    """
    rounded = f"{x:.8f}"
    if abs(float(rounded) - x) >= 1e-12:
        raise ValueError(f"float_to_wire: {x} not representable at 8 decimals")
    if rounded == "-0":
        rounded = "0"
    normalized = Decimal(rounded).normalize()
    return f"{normalized:f}"


def to_cloid_hex(client_id) -> str | None:
    """128-bit client order id as 0x + 32 lowercase hex chars."""
    if client_id is None:
        return None
    s = str(client_id).strip()
    if s == "":
        return None
    if s.startswith("0x"):
        digits = s[2:]
    elif s.isdigit():
        digits = format(int(s), "x")
    else:
        # Hash arbitrary strings into a 128-bit space deterministically.
        digits = keccak(text=s).hex()[:32]
    if len(digits) > 32:
        digits = digits[-32:]
    return "0x" + digits.rjust(32, "0").lower()


def normalize_price(px: float, sz_decimals: int, is_perp: bool = True) -> float:
    """Round a price to HL rules: at most (MAX_DECIMALS - sz_decimals) decimal
    places (MAX_DECIMALS = 6 perp, 8 spot) AND at most 5 significant figures —
    EXCEPT integer prices, which are always allowed regardless of sig figs.
    Returns a float (caller wires via float_to_wire). Raises on non-finite input
    (no silent fallback)."""
    import math

    if px is None:
        raise ValueError("normalize_price: price is None")
    pf = float(px)
    if math.isnan(pf) or math.isinf(pf):
        raise ValueError(f"normalize_price: NaN/Inf price={pf}")
    if pf == 0:
        return 0.0
    max_decimals = 6 if is_perp else 8
    allowed_dp = max(0, max_decimals - sz_decimals)
    if pf == int(pf):
        return float(int(round(pf)))  # integers always allowed
    # First cap decimal places.
    r = round(pf, allowed_dp)
    if r == int(r):
        return float(int(r))
    # Then enforce 5 significant figures (integers are exempt above).
    int_digits = len(str(abs(int(r))))
    if int_digits >= 5:
        return float(int(round(r)))  # 5+ integer digits -> nearest integer
    dp = min(allowed_dp, 5 - int_digits)
    return round(r, dp)
