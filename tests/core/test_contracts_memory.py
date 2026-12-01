"""Every port contract on the in-memory implementations (plan 7.2, `memory`).

The contracts must hold for any standard shop `contracts.Harness` allows, not only for the
example prices: they also run on a shop where the cheapest period costs 900 ₽ and on one with
referral levels of 2, 1 and 1 %.
"""

from dataclasses import replace

import pytest

from vless_shopbot_core.testing import data
from vless_shopbot_core.testing.contracts import CONTRACTS
from vless_shopbot_core.testing.fakes import MemoryHarness, MemoryPlatform


def _dearer():
    base, plus = data.BASE_TARIFF, data.PLUS_TARIFF
    month, quarter = base.options
    return (
        replace(
            base,
            options=(
                replace(month, price_kop=90_000, price_stars=600),
                replace(quarter, price_kop=250_000, price_stars=1_700),
            ),
        ),
        replace(plus, options=(replace(plus.options[0], price_kop=99_900, price_stars=700),)),
    )


VARIANTS = {
    "example": dict(),
    "price-900": dict(tariffs=_dearer()),
    "levels-2-1-1": dict(settings={"referrals.levels": "2, 1, 1"}),
}


@pytest.mark.parametrize("variant", VARIANTS)
@pytest.mark.parametrize("item", CONTRACTS, ids=lambda item: item.id)
async def test_contract(item, variant):
    # memory has every capability and harness hook, so no contract is skipped here.
    await item.run(MemoryHarness(MemoryPlatform(**VARIANTS[variant])))


def test_the_variants_really_differ():
    dearer = MemoryPlatform(**VARIANTS["price-900"])
    assert dearer.state(dearer.add_shop()).tariffs[0].options[0].price_kop == 90_000
    levels = MemoryPlatform(**VARIANTS["levels-2-1-1"])
    shop = levels.state(levels.add_shop())
    assert [int(p) for p in shop.settings.referrals.levels] == [2, 1, 1]
