"""Every port contract on the standalone implementations (plan 7.2, `standalone`).

Ports whose module is not written yet raise `NotYetImplemented`, harness hooks not written yet
raise `NotApplicable`; both are reported as skipped with the reason.
"""

import pytest

from shop_bot.standalone import NotYetImplemented
from vless_shopbot_core.testing.contracts import CONTRACTS, NotApplicable


@pytest.mark.parametrize("item", CONTRACTS, ids=lambda item: item.id)
async def test_contract(item, standalone_harness):
    try:
        await item.run(standalone_harness)
    except NotYetImplemented as reason:
        pytest.skip(f"not yet implemented: {reason}")
    except NotApplicable as reason:
        pytest.skip(f"not applicable: {reason}")
