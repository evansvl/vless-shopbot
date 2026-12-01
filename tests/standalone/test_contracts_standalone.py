"""Every port contract on the standalone implementations (plan 7.2, `standalone`).

Ports whose module is not written yet raise `NotYetImplemented`, harness hooks not written yet
raise `NotApplicable`; both are reported as skipped with the reason. `KNOWN_GAPS` are contracts
that need what standalone refuses until a later plan row; they are strict expected failures, so
the row that closes the gap must remove them.
"""

import pytest

from shop_bot.standalone import NotYetImplemented
from vless_shopbot_core.testing.contracts import CONTRACTS, NotApplicable

SECOND_SUBSCRIPTION = (
    "a second subscription of one customer: the engine keeps one per account until row 3.4 and "
    "shop_0026 (plan 10.13 p. 4); the balance steps before it pass"
)
KNOWN_GAPS = {
    "Catalog.the_welcome_discount_applies_to_a_balance_payment": SECOND_SUBSCRIPTION,
    "Payments.bonuses_are_reserved_released_and_spent_late": SECOND_SUBSCRIPTION,
}


def _marked(item):
    gap = KNOWN_GAPS.get(item.id)
    marks = [pytest.mark.xfail(reason=gap, strict=True)] if gap else []
    return pytest.param(item, id=item.id, marks=marks)


@pytest.mark.parametrize("item", [_marked(item) for item in CONTRACTS])
async def test_contract(item, standalone_harness):
    try:
        await item.run(standalone_harness)
    except NotYetImplemented as reason:
        pytest.skip(f"not yet implemented: {reason}")
    except NotApplicable as reason:
        pytest.skip(f"not applicable: {reason}")
