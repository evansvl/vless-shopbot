"""Nano (XNO) payments straight to the shop's own address.

No processor and no API key: the price in XNO is turned into an exact amount in
raw (1 XNO = 10^30 raw) that is unique among open invoices, the customer pays
it from any Nano wallet, and a public node is asked whether a confirmed send of
exactly that amount reached the shop's address. Each send block can pay one
invoice only.
"""

import hashlib
import logging
import re
import secrets
import time
from decimal import ROUND_CEILING, Decimal

import aiohttp

logger = logging.getLogger(__name__)

RAW_PER_XNO = 10**30
DEFAULT_NODE_URL = "https://rainstorm.city/api"
INVOICE_LIFETIME_SECONDS = 30 * 60
LATE_GRACE_SECONDS = 10 * 60
CLOCK_SKEW_SECONDS = 60

# The price is rounded up to 0.001 XNO and a tag of 0.000001-0.000999 XNO is
# added, so every open invoice has its own amount and the customer never sees
# more than six decimals.
_PRICE_STEP_RAW = 10**27
_TAG_STEP_RAW = 10**24
_TAG_MAX = 999

_ALPHABET = "13456789abcdefghijkmnopqrstuwxyz"
_ADDRESS_RE = re.compile(r"^(?:nano|xrb)_[13][13456789abcdefghijkmnopqrstuwxyz]{59}$")


def _decode(chars: str) -> int:
    value = 0
    for c in chars:
        value = value * 32 + _ALPHABET.index(c)
    return value


def is_valid_address(address: str) -> bool:
    """Format and BLAKE2b-40 checksum of a nano_/xrb_ address."""
    if not isinstance(address, str) or not _ADDRESS_RE.match(address):
        return False
    body = address.split("_", 1)[1]
    public_key = _decode(body[:52]).to_bytes(33, "big")[1:]
    checksum = _decode(body[52:]).to_bytes(5, "big")
    expected = hashlib.blake2b(public_key, digest_size=5).digest()[::-1]
    return checksum == expected


def raw_to_xno(raw: int) -> str:
    """Exact decimal string, without trailing zeros."""
    whole, frac = divmod(int(raw), RAW_PER_XNO)
    frac_str = str(frac).rjust(30, "0").rstrip("0")
    return f"{whole}.{frac_str}" if frac_str else str(whole)


def quote_raw(price_xno: Decimal, taken: set[int]) -> int | None:
    """A unique amount in raw for a new invoice, or None if every tag is taken."""
    if price_xno <= 0:
        return None
    base = int((price_xno * RAW_PER_XNO / _PRICE_STEP_RAW).to_integral_value(rounding=ROUND_CEILING)) * _PRICE_STEP_RAW
    tags = list(range(1, _TAG_MAX + 1))
    start = secrets.randbelow(_TAG_MAX)
    for i in range(_TAG_MAX):
        raw = base + tags[(start + i) % _TAG_MAX] * _TAG_STEP_RAW
        if raw not in taken:
            return raw
    return None


def payment_uri(address: str, raw: int) -> str:
    return f"nano:{address}?amount={raw}"


async def _rpc(session: aiohttp.ClientSession, node_url: str, payload: dict) -> dict:
    async with session.post(node_url, json=payload, timeout=aiohttp.ClientTimeout(total=15)) as response:
        response.raise_for_status()
        return await response.json(content_type=None)


async def _candidate_sends(session: aiohttp.ClientSession, node_url: str, address: str, min_raw: int) -> list[str]:
    """Hashes of send blocks to the address: receivable ones and recent receives."""
    hashes: list[str] = []
    receivable = await _rpc(session, node_url, {
        "action": "receivable", "account": address, "count": "100",
        "threshold": str(min_raw), "source": "true",
    })
    blocks = receivable.get("blocks")
    if isinstance(blocks, dict):
        hashes.extend(blocks.keys())

    history = await _rpc(session, node_url, {
        "action": "account_history", "account": address, "count": "100", "raw": "true",
    })
    if history.get("error") and history.get("error") != "Account not found":
        raise RuntimeError(f"account_history: {history['error']}")
    entries = history.get("history")
    if isinstance(entries, list):
        for entry in entries:
            if entry.get("subtype") in ("receive", "open") and entry.get("link"):
                hashes.append(entry["link"])
    return hashes


async def find_payments(invoices: list[dict], address: str, node_url: str | None = None,
                        session: aiohttp.ClientSession | None = None) -> dict[str, str]:
    """Match open invoices against the node.

    `invoices` items carry `payment_id`, `raw`, `created` and `expires` (Unix
    seconds). Returns {payment_id: send block hash} for every invoice paid by a
    confirmed send of exactly its amount to `address`, sent between its
    creation and its expiry plus the grace period. The caller still has to claim
    each hash, so that one block never pays two invoices.
    """
    if not invoices:
        return {}
    node_url = node_url or DEFAULT_NODE_URL
    own_session = session is None
    session = session or aiohttp.ClientSession()
    try:
        by_raw = {int(inv["raw"]): inv for inv in invoices}
        hashes = await _candidate_sends(session, node_url, address, min(by_raw))
        if not hashes:
            return {}
        info = await _rpc(session, node_url, {
            "action": "blocks_info", "hashes": list(dict.fromkeys(hashes)),
            "json_block": "true",
        })
        found: dict[str, str] = {}
        for block_hash, block in (info.get("blocks") or {}).items():
            if str(block.get("confirmed")) != "true" or block.get("subtype") != "send":
                continue
            contents = block.get("contents") or {}
            if contents.get("link_as_account") != address and contents.get("destination") != address:
                continue
            invoice = by_raw.get(int(block.get("amount", "0")))
            if not invoice or invoice["payment_id"] in found:
                continue
            sent_at = int(block.get("local_timestamp", "0"))
            if sent_at and not (invoice["created"] - CLOCK_SKEW_SECONDS <= sent_at
                                <= invoice["expires"] + LATE_GRACE_SECONDS):
                continue
            found[invoice["payment_id"]] = block_hash
        return found
    finally:
        if own_session:
            await session.close()


def new_invoice_fields(raw: int, now: float | None = None) -> dict:
    created = int(now if now is not None else time.time())
    return {"nano_raw": str(raw), "nano_created": created, "nano_expires": created + INVOICE_LIFETIME_SECONDS}
