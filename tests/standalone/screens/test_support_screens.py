"""Section «Поддержка» of the core bot on standalone Postgres (row 3.6a).

The same flows as tests/core/test_support.py; the owner's answers and closing go through the
web panel's `SupportInbox` (harness hooks).
"""

from __future__ import annotations

import pytest
from core.test_support import FLOWS


@pytest.mark.parametrize("flow", FLOWS, ids=lambda flow: flow.__name__)
async def test_support_flow_on_standalone(flow, standalone_screens):
    await flow(standalone_screens)
