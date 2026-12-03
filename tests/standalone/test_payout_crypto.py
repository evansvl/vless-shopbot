"""AES-256-GCM sealing of payout details with key ids for rotation (spec 3.3, row 2.6)."""

from __future__ import annotations

import base64
import logging
import os

import pytest

from shop_bot.standalone.payout_crypto import key_id, payout_cipher
from vless_shopbot_core.errors import Conflict

DETAILS = "4111 1111 1111 1111"


def new_key() -> str:
    return base64.b64encode(os.urandom(32)).decode()


def test_a_sealed_value_opens_for_its_customer_and_method():
    key = new_key()
    cipher = payout_cipher(key)
    sealed = cipher.seal(DETAILS, 1001, "card")
    version, kid, nonce, body = sealed.decode().split(":")
    assert (version, kid) == ("v1", key_id(base64.b64decode(key)))
    assert len(base64.b64decode(nonce)) == 12 and DETAILS.encode() not in sealed
    assert cipher.open(sealed, [1001], "card") == DETAILS
    assert cipher.seal(DETAILS, 1001, "card") != sealed, "a new nonce each time"


@pytest.mark.parametrize("where", ["ciphertext", "nonce"])
def test_a_tampered_value_does_not_open(where):
    cipher = payout_cipher(new_key())
    version, kid, nonce, body = cipher.seal(DETAILS, 1001, "card").decode().split(":")
    raw = bytearray(base64.b64decode(body if where == "ciphertext" else nonce))
    raw[0] ^= 1
    changed = base64.b64encode(bytes(raw)).decode()
    parts = (
        [version, kid, nonce, changed] if where == "ciphertext" else [version, kid, changed, body]
    )
    with pytest.raises(Conflict) as raised:
        cipher.open(":".join(parts).encode(), [1001], "card")
    assert raised.value.code == "details_unreadable"


@pytest.mark.parametrize(("account", "method"), [(1002, "card"), (1001, "sbp")])
def test_a_value_of_another_customer_or_method_does_not_open(account, method):
    cipher = payout_cipher(new_key())
    sealed = cipher.seal(DETAILS, 1001, "card")
    with pytest.raises(Conflict) as raised:
        cipher.open(sealed, [account], method)
    assert raised.value.code == "details_unreadable"
    assert cipher.open(sealed, [account, 1001], "card") == DETAILS, "a merged account opens it"


def test_rotation_reads_with_old_keys_and_writes_with_the_new_one():
    old, older, new = new_key(), new_key(), new_key()
    sealed_old = payout_cipher(old).seal(DETAILS, 1001, "card")
    sealed_older = payout_cipher(older).seal(DETAILS, 1001, "card")
    rotated = payout_cipher(new, f"{old}, {older}")
    assert rotated.open(sealed_old, [1001], "card") == DETAILS
    assert rotated.open(sealed_older, [1001], "card") == DETAILS
    fresh = rotated.seal(DETAILS, 1001, "card")
    assert fresh.decode().split(":")[1] == key_id(base64.b64decode(new))
    assert payout_cipher(None, new).open(fresh, [1001], "card") == DETAILS


def test_an_unknown_key_id_is_a_clear_error():
    sealed = payout_cipher(new_key()).seal(DETAILS, 1001, "card")
    with pytest.raises(Conflict) as raised:
        payout_cipher(new_key()).open(sealed, [1001], "card")
    assert raised.value.code == "details_key_unknown"
    assert sealed.decode().split(":")[1] in str(raised.value.message)


@pytest.mark.parametrize(
    ("current", "old", "code"),
    [
        (None, None, "secrets_key_missing"),
        ("not-a-key", None, "secrets_key_invalid"),
        # A fixed id: a random one differs between xdist workers, which then refuse to start.
        pytest.param(
            base64.b64encode(os.urandom(16)).decode(),
            None,
            "secrets_key_invalid",
            id="random-16-bytes-None-secrets_key_invalid",
        ),
    ],
)
def test_sealing_needs_a_valid_installation_key(current, old, code):
    with pytest.raises(Conflict) as raised:
        payout_cipher(current, old).seal(DETAILS, 1001, "card")
    assert raised.value.code == code


def test_no_error_or_log_shows_the_details(caplog):
    caplog.set_level(logging.DEBUG)
    cipher = payout_cipher(new_key())
    sealed = cipher.seal(DETAILS, 1001, "card")
    errors = []
    for attempt in (
        lambda: cipher.open(sealed, [1002], "card"),
        lambda: payout_cipher(new_key()).open(sealed, [1001], "card"),
        lambda: cipher.open(sealed[:-4] + b"AAAA", [1001], "card"),
    ):
        with pytest.raises(Conflict) as raised:
            attempt()
        errors.append(raised.value)
    shown = " ".join(f"{e!r} {e} {e.message}" for e in errors) + caplog.text
    assert "4111" not in shown
