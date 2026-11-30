"""Test support shipped with the core (plan 7.1, 7.2).

- `fakes`: in-memory implementations of every port. One `MemoryPlatform` serves many shops
  and bots, so tests can check that data of one shop is never visible from another.
- `contracts`: test functions per port that take a `Harness`. The bot repository runs them on
  `memory` and on standalone; vpn.supply runs the same functions on its hosted adapters.
- `data`: the standard example shop: «Example VPN», @example_vpn_bot, addresses on *.example.

Nothing here imports pytest: the contracts raise `AssertionError` like plain test code.
"""

from .. import PORTS_VERSION

__all__ = ["PORTS_VERSION"]
