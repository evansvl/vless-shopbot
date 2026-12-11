"""Row 3.8: the held subscription, the open link rotation and the paid order under review.

The fields are optional with safe defaults (ports 3.1): an adapter built against 3.0 keeps its
behaviour. They are not validated in the model; the core reads them fail-closed, and the port
contracts (`held_subscription_offers_nothing`, `open_rotation_hides_the_link`) make every
adapter hand out nothing for a held subscription itself.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest

import vless_shopbot_core
from vless_shopbot_core.models import LegalEdition, Payment, Subscription
from vless_shopbot_core.testing.contracts import CONTRACTS
from vless_shopbot_core.testing.fakes import MemoryHarness, MemoryPlatform
from vless_shopbot_core.texts import TEXTS, Texts, validate_override

CONTRACT = {item.id: item for item in CONTRACTS}
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
HELD_TEXTS = (
    "subscription_held_card",
    "subscription_state_archived",
    "subscription_state_review",
    "retention_pending",
    "retention_in_flight",
    "retention_review",
    "retention_archived",
)


def test_the_new_fields_default_to_the_3_0_behaviour():
    sub = Subscription(
        id="s1",
        seq=1,
        status="active",
        is_trial=False,
        started_at=NOW,
        expires_at=NOW,
    )
    assert (sub.retention, sub.rotation) == ("none", "none")
    payment = Payment(
        id="p1",
        kind="purchase",
        method="merchant",
        status="succeeded",
        payer_tg_user_id=1,
        created_at=NOW,
        terms=LegalEdition(
            id="t1", kind="terms", version=1, template_version=1, conditions_hash="example"
        ),
    )
    assert payment.review is False
    assert vless_shopbot_core.PORTS_VERSION == "3.1"


@pytest.mark.parametrize("key", HELD_TEXTS)
def test_the_held_texts_render_and_can_be_overridden(key):
    texts = Texts({}, {"brand": "Example VPN"})
    rendered = texts(key, **dict.fromkeys(TEXTS[key].placeholders, "Базовый"))
    assert rendered.strip() and "{" not in rendered
    assert validate_override(key, TEXTS[key].default) == TEXTS[key].default


def test_the_held_card_names_the_tariff_and_the_state():
    texts = Texts({}, {"brand": "Example VPN"})
    card = texts(
        "subscription_held_card", product="Базовый", status=texts("subscription_state_archived")
    )
    assert card == "Тариф: Базовый\nСостояние: Архив"


# The contracts on the memory fake pass in test_contracts_memory.py; here each one must catch
# a memory fake that breaks its rule.


class HandsOutTheLink(MemoryPlatform):
    async def connection(self, s, customer_id, subscription_id):
        info = await super().connection(s, customer_id, subscription_id)
        link = self._shop(s).links[subscription_id]
        return replace(info, url=link)


class ListsHeldDevices(MemoryPlatform):
    async def devices(self, s, subscription):
        return list(self._shop(s).devices.get(subscription.id, []))


class RemovesHeldDevices(MemoryPlatform):
    @staticmethod
    def _check_not_held(subscription):
        return None


class ForgetsTheMapping(MemoryPlatform):
    def _view(self, subscription):
        return replace(super()._view(subscription), retention="none")


@pytest.mark.parametrize(
    "broken, contract",
    [
        (HandsOutTheLink, "held_subscription_offers_nothing"),
        (ListsHeldDevices, "held_subscription_offers_nothing"),
        (RemovesHeldDevices, "held_subscription_offers_nothing"),
        (ForgetsTheMapping, "held_subscription_offers_nothing"),
        (ForgetsTheMapping, "retention_stays_within_declared_states"),
        (HandsOutTheLink, "open_rotation_hides_the_link"),
    ],
)
async def test_each_contract_catches_a_broken_adapter(broken, contract):
    with pytest.raises(AssertionError):
        await CONTRACT[f"Subscriptions.{contract}"].run(MemoryHarness(broken()))


class DeclaresNoArchive(MemoryHarness):
    def hold_states(self):
        return ("pending", "review")


async def test_archived_is_required_of_every_harness():
    with pytest.raises(AssertionError, match="every backend"):
        await CONTRACT["Subscriptions.held_subscription_offers_nothing"].run(
            DeclaresNoArchive(MemoryPlatform())
        )
