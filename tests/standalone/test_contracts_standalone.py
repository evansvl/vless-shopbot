"""Every port contract on the standalone implementations (plan 7.2, `standalone`).

Ports whose module is not written yet raise `NotYetImplemented`, harness hooks not written yet
raise `NotApplicable`; both are reported as skipped with the reason. `KNOWN_GAPS` are contracts
that need what standalone refuses until a later plan row; they are strict expected failures, so
the row that closes the gap must remove them.
"""

import pytest

from shop_bot.standalone import NotYetImplemented
from vless_shopbot_core.testing.contracts import CONTRACTS, NotApplicable

_ROW_38 = "row 3.8, commit 4e: standalone maps retention and rotation, fences the devices"
KNOWN_GAPS: dict[str, str] = {
    "Subscriptions.held_subscription_offers_nothing": _ROW_38,
    "Subscriptions.retention_stays_within_declared_states": _ROW_38,
    "Subscriptions.open_rotation_hides_the_link": _ROW_38,
}
"""Contract id -> why standalone cannot pass it yet (strict: the closing commit removes it)."""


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
