"""Encryption of payout details (spec 3.3 payout_details.details_enc, row 2.6).

AES-256-GCM under the installation key, with a key id for rotation:

- `SHOPBOT_SECRETS_KEY` is the base64 of 32 random bytes (the installer creates it, plan row
  6.2); `SHOPBOT_SECRETS_KEY_OLD` may list earlier keys, comma-separated, that still read;
- the key id is the first 8 hex characters of sha256 of the key bytes;
- a sealed value is `v1:<kid>:<base64 nonce of 12 bytes>:<base64 ciphertext with tag>`, stored
  as ASCII bytes; the associated data binds it to the customer and the method, so a value
  moved to another row or method does not open.

New values are always sealed with the current key; reading picks the key by its id. Errors
name the problem, never the details.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from vless_shopbot_core.errors import Conflict

__all__ = ["KEY_ENV", "OLD_KEYS_ENV", "PayoutCipher", "key_id", "payout_cipher"]

KEY_ENV = "SHOPBOT_SECRETS_KEY"
OLD_KEYS_ENV = "SHOPBOT_SECRETS_KEY_OLD"
VERSION = "v1"
NONCE_BYTES = 12


def key_id(key: bytes) -> str:
    """The id a sealed value names its key by."""
    return hashlib.sha256(key).hexdigest()[:8]


def _key(value: str, name: str) -> bytes:
    text = value.strip()
    try:
        key = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        try:
            key = base64.urlsafe_b64decode(text)
        except (binascii.Error, ValueError):
            key = b""
    if len(key) != 32:
        raise Conflict(
            f"Ключ {name} в .env неверный: нужны 32 случайных байта в base64.",
            "secrets_key_invalid",
        )
    return key


def associated_data(account_id: int | str, method: str) -> bytes:
    """What a sealed value is bound to: the customer and the payout method."""
    return f"vless-shopbot:payout-details:{account_id}:{method}".encode()


@dataclass(frozen=True)
class PayoutCipher:
    """The current key (seals) and every key that still opens, by key id."""

    current: bytes | None
    keys: Mapping[str, bytes]

    def seal(self, details: str, account_id: int | str, method: str) -> bytes:
        if self.current is None:
            raise Conflict(
                f"Реквизиты нельзя сохранить: не задан ключ шифрования {KEY_ENV} в .env.",
                "secrets_key_missing",
            )
        nonce = os.urandom(NONCE_BYTES)
        sealed = AESGCM(self.current).encrypt(
            nonce, details.encode(), associated_data(account_id, method)
        )
        parts = (
            VERSION,
            key_id(self.current),
            base64.b64encode(nonce).decode(),
            base64.b64encode(sealed).decode(),
        )
        return ":".join(parts).encode()

    def open(self, value: bytes, account_ids: Iterable[int | str], method: str) -> str:
        """The details; `account_ids` are the customer and the accounts merged into it."""
        try:
            version, kid, nonce, sealed = value.decode("ascii").split(":")
            nonce_bytes = base64.b64decode(nonce, validate=True)
            sealed_bytes = base64.b64decode(sealed, validate=True)
        except (UnicodeDecodeError, ValueError, binascii.Error):
            raise Conflict("Реквизиты повреждены.", "details_unreadable") from None
        if version != VERSION or len(nonce_bytes) != NONCE_BYTES:
            raise Conflict("Реквизиты повреждены.", "details_unreadable")
        key = self.keys.get(kid)
        if key is None:
            raise Conflict(
                f"Реквизиты зашифрованы ключом {kid}, его нет ни в {KEY_ENV}, ни в {OLD_KEYS_ENV}.",
                "details_key_unknown",
            )
        for account_id in account_ids:
            try:
                plain = AESGCM(key).decrypt(
                    nonce_bytes, sealed_bytes, associated_data(account_id, method)
                )
            except InvalidTag:
                continue
            return plain.decode()
        raise Conflict("Реквизиты повреждены или не этого пользователя.", "details_unreadable")


def payout_cipher(current: str | None, old: str | None = None) -> PayoutCipher:
    """The cipher of `SHOPBOT_SECRETS_KEY` and the comma-separated `SHOPBOT_SECRETS_KEY_OLD`.

    Without a current key nothing is sealed (`secrets_key_missing`); an old key alone still opens.
    """
    keys: dict[str, bytes] = {}
    for value in (old or "").split(","):
        if value.strip():
            key = _key(value, OLD_KEYS_ENV)
            keys[key_id(key)] = key
    key = _key(current, KEY_ENV) if current and current.strip() else None
    if key is not None:
        keys[key_id(key)] = key
    return PayoutCipher(key, keys)
