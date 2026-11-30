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

`TODO_1_7` lists the money rules of spec 4.13 and 4.14 that become contracts with row 1.7.
"""

from ... import PORTS_VERSION
from . import customers, delivery, money, payments, shop, subscriptions
from ._support import REGISTRY, Contract, NotApplicable, raises
from .harness import Harness, Sent
from .money import TODO_1_7

CONTRACTS: tuple[Contract, ...] = tuple(REGISTRY)

__all__ = [
    "CONTRACTS",
    "PORTS_VERSION",
    "TODO_1_7",
    "Contract",
    "Harness",
    "NotApplicable",
    "Sent",
    "by_port",
    "raises",
]

# The modules register their contracts on import.
_MODULES = (customers, delivery, money, payments, shop, subscriptions)


def by_port() -> dict[str, tuple[Contract, ...]]:
    """Contracts grouped by the port they check."""
    grouped: dict[str, list[Contract]] = {}
    for item in CONTRACTS:
        grouped.setdefault(item.port, []).append(item)
    return {port: tuple(items) for port, items in grouped.items()}
