"""Every port contract on the in-memory implementations (plan 7.2, `memory`)."""

import pytest

from vless_shopbot_core.testing.contracts import CONTRACTS
from vless_shopbot_core.testing.fakes import MemoryHarness


@pytest.mark.parametrize("item", CONTRACTS, ids=lambda item: item.id)
async def test_contract(item):
    # memory has every capability and harness hook, so no contract is skipped here.
    await item.run(MemoryHarness())
