"""Standalone implementations of the core ports (plan 3.3, rows 2.1–2.6).

Each module builds its ports with one factory, `make(ctx: StandaloneContext)`, and returns
them in the order below (one port alone, several as a tuple; `None` for an optional port that
the installation switches off):

    settings.make(ctx)  -> (SettingsSource, SettingsEditor)                          row 2.1
    store.make(ctx)     -> (Customers, Catalog, Subscriptions, Promos | None,
                            Storefront, Legal)                                       row 2.2
    payments.make(ctx)  -> (Payments, MerchantGateway)                               row 2.3
    panel.make(ctx)     -> PanelBackend                                              row 2.4
    outbox.make(ctx)    -> Outbox                                                    row 2.4
    jobs.make(ctx)      -> Jobs                                                      row 2.4
    balance.make(ctx)   -> Balance                                                   row 2.6
    referrals.make(ctx) -> Referrals | None                                          row 2.6
    support.make(ctx)   -> SupportDesk                                               row 3.6a
    store.card.make(ctx) -> SubscriptionExtrasSource                                 row 3.3

The `Clock` port is `ctx.clock`. Until a module exists its ports are stubs that raise
`NotYetImplemented`. Modules are imported lazily; an import error inside an existing module is
not hidden. Ports reach each other through `ctx.port(name)` at call time.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass
from types import ModuleType

from vless_shopbot_core.ports import (
    Backends,
    Balance,
    Catalog,
    Customers,
    Jobs,
    Legal,
    MerchantGateway,
    Outbox,
    PanelBackend,
    Payments,
    Promos,
    Referrals,
    SettingsEditor,
    SettingsSource,
    Storefront,
    SubscriptionExtrasSource,
    Subscriptions,
    SupportDesk,
)

from .context import StandaloneContext, SystemClock
from .stubs import NotYetImplemented, is_stub, stub

__all__ = [
    "MODULES",
    "NotYetImplemented",
    "StandaloneContext",
    "SystemClock",
    "backends_of",
    "build_backends",
    "is_stub",
]

OPTIONAL = frozenset({"promos", "referrals"})
"""Ports a factory may return as None: the capability is switched off."""


@dataclass(frozen=True)
class Module:
    """A standalone module, the plan row that writes it and the ports its `make` returns."""

    name: str
    row: str
    ports: tuple[tuple[str, type], ...]
    """(`Backends` field or "settings_editor", port protocol), in the order `make` returns."""


MODULES: tuple[Module, ...] = (
    Module("settings", "2.1", (("settings", SettingsSource), ("settings_editor", SettingsEditor))),
    Module(
        "store",
        "2.2",
        (
            ("customers", Customers),
            ("catalog", Catalog),
            ("subscriptions", Subscriptions),
            ("promos", Promos),
            ("storefront", Storefront),
            ("legal", Legal),
        ),
    ),
    Module("payments", "2.3", (("payments", Payments), ("merchant", MerchantGateway))),
    Module("panel", "2.4", (("panel", PanelBackend),)),
    Module("outbox", "2.4", (("outbox", Outbox),)),
    Module("jobs", "2.4", (("jobs", Jobs),)),
    Module("balance", "2.6", (("balance", Balance),)),
    Module("referrals", "2.6", (("referrals", Referrals),)),
    Module("support", "3.6a", (("support_desk", SupportDesk),)),
    Module("store.card", "3.3", (("extras", SubscriptionExtrasSource),)),
)


def build_backends(ctx: StandaloneContext) -> Backends:
    """The `Backends` of the installation; also fills `ctx.ports` for calls between modules."""
    ctx.ports.clear()
    ctx.ports["clock"] = ctx.clock
    for module in MODULES:
        ctx.ports.update(_build(module, ctx))
    return backends_of(ctx)


def backends_of(ctx: StandaloneContext) -> Backends:
    """The `Backends` `build_backends` already made for `ctx`, without building them again."""
    return Backends(**{name: port for name, port in ctx.ports.items() if name != "settings_editor"})


def _build(module: Module, ctx: StandaloneContext) -> dict[str, object]:
    loaded = _import(module.name)
    if loaded is None:
        where = f"{__name__}.{module.name}"
        return {name: stub(port, where, module.row) for name, port in module.ports}
    made = loaded.make(ctx)
    values = made if len(module.ports) > 1 else (made,)
    if not isinstance(values, tuple) or len(values) != len(module.ports):
        expected = ", ".join(port.__name__ for _, port in module.ports)
        raise TypeError(f"{module.name}.make must return ({expected})")
    ports = dict(zip((name for name, _ in module.ports), values, strict=True))
    for name, value in ports.items():
        if value is None and name not in OPTIONAL:
            raise TypeError(f"{module.name}.make returned None for {name}")
    return ports


def _import(name: str) -> ModuleType | None:
    qualified = f"{__name__}.{name}"
    try:
        return importlib.import_module(qualified)
    except ModuleNotFoundError as error:
        if error.name != qualified:
            raise
        return None
