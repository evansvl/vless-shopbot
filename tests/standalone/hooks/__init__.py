"""Harness hooks of each standalone area, one module per area (plan 8, rows 2.1–2.6, 3.6a).

`StandaloneHarness` calls these functions with its `Shop` (scope, context, database and fakes);
the module of an area is written together with that area's ports and is the only file of the
harness its author edits. Every module has `async def seed(shop)`, which turns the fresh
database into the standard shop of `contracts.Harness` for its area. A hook that is not written
yet raises `pending(...)`, so the contracts that need it are skipped as not applicable.
"""

from vless_shopbot_core.testing.contracts import NotApplicable


def pending(area: str, row: str, hook: str) -> NotApplicable:
    """The error of a hook that its area has not written yet."""
    return NotApplicable(f"standalone harness hook {area}.{hook} is not written yet (row {row})")
