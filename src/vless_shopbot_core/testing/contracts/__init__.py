"""Contract tests of the ports (plan 7.2).

Every contract is an async function that takes a `Harness` and raises `AssertionError` when the
implementation breaks a rule of `ports`, `models` or the spec. The package is shipped with the
core, so vpn.supply runs the same functions on its hosted adapters. A pytest runner looks like:

    @pytest.mark.parametrize("item", CONTRACTS, ids=lambda item: item.id)
    async def test_contract(item, harness):
        try:
            await item.run(harness)
        except NotApplicable as reason:
            pytest.skip(str(reason))

Rules the contracts encode, across ports:

- a creating call repeated with the same `request_key` changes nothing and returns the first
  result; the key is unique per (method, key);
- data of one shop is never visible from another, and a customer never sees another
  customer's records: a foreign id is `NotFound` or None, as the port says;
- money is integer kopecks, balances never go below zero, a payment is applied exactly once;
- `TemporaryFailure` leaves the port and a failed call writes nothing.

The money rules of spec 4.13 and 4.14 are checked through the ports and through the harness
hooks that stand for provider events and owner actions (`provider_event`, `decide_withdrawal`,
`annul_referral`), which are not ports: the core never calls them.
"""

from ... import PORTS_VERSION
from . import customers, delivery, extras, money, money_rules, payments, shop, subscriptions
from ._support import REGISTRY, Contract, NotApplicable, failure_line, raises
from .harness import Harness, Sent

CONTRACTS: tuple[Contract, ...] = tuple(REGISTRY)

__all__ = [
    "CONTRACTS",
    "PORTS_VERSION",
    "Contract",
    "Harness",
    "NotApplicable",
    "Sent",
    "by_port",
    "failure_line",
    "raises",
]

# The modules register their contracts on import.
_MODULES = (customers, delivery, extras, money, money_rules, payments, shop, subscriptions)


def by_port() -> dict[str, tuple[Contract, ...]]:
    """Contracts grouped by the port they check."""
    grouped: dict[str, list[Contract]] = {}
    for item in CONTRACTS:
        grouped.setdefault(item.port, []).append(item)
    return {port: tuple(items) for port, items in grouped.items()}
