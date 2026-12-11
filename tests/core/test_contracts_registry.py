"""The contract registry itself: coverage of every port, and contracts that catch broken fakes."""

import re
from dataclasses import replace

import pytest

import vless_shopbot_core
from vless_shopbot_core import ports
from vless_shopbot_core.errors import TemporaryFailure
from vless_shopbot_core.testing import fakes
from vless_shopbot_core.testing.contracts import (
    CONTRACTS,
    PORTS_VERSION,
    NotApplicable,
    by_port,
    failure_line,
    raises,
)
from vless_shopbot_core.testing.fakes import MemoryHarness, MemoryPlatform
from vless_shopbot_core.testing.fakes.state import Sent

CONTRACT = {item.id: item for item in CONTRACTS}


def test_ports_version_is_major_minor():
    assert vless_shopbot_core.PORTS_VERSION == PORTS_VERSION
    assert re.fullmatch(r"\d+\.\d+", PORTS_VERSION)


def test_every_port_has_contracts():
    names = set(ports.__all__) - {"Backends"}
    grouped = by_port()
    assert names <= set(grouped), sorted(names - set(grouped))
    assert set(grouped) <= names, sorted(set(grouped) - names)
    assert len(CONTRACT) == len(CONTRACTS), "contract ids repeat"


def test_no_money_rule_is_left_as_a_todo():
    import vless_shopbot_core.testing.contracts as contracts

    assert not hasattr(contracts, "TODO_1_7")


def test_memory_platform_fits_every_port():
    harness = MemoryHarness()
    platform = harness.platform
    scope = platform.add_shop()
    built = harness.backends(scope)
    assert built.promos is platform and built.referrals is platform
    assert isinstance(platform, ports.BotDirectory)
    assert isinstance(harness.settings_editor(scope), ports.SettingsEditor)
    for name in ports.__all__:
        port = getattr(ports, name)
        if name in ("Backends", "OperationsQueue"):
            continue
        for method in ports._methods(port):
            if name == "SettingsEditor":
                continue
            assert ports._mismatch(port, method, platform) is None, (name, method)


def test_memory_without_optional_capabilities_hides_ports():
    platform = MemoryPlatform(capabilities={"bonuses"})
    built = platform.backends(platform.add_shop())
    assert built.promos is None and built.referrals is None


async def test_contracts_needing_a_capability_report_not_applicable():
    harness = MemoryHarness(MemoryPlatform(capabilities=set()))
    with raises(NotApplicable):
        await CONTRACT["Subscriptions.claim_counts_attempts_and_stops_at_the_limit"].run(harness)


def test_raises_needs_the_exception():
    with pytest.raises(AssertionError, match="expected ValueError"):
        with raises(ValueError):
            pass
    with pytest.raises(KeyError):
        with raises(ValueError):
            raise KeyError("other")


# Broken implementations: each one breaks a single rule, and its contract must fail.


class OpenTwice(MemoryPlatform):
    async def open(self, s, customer_id, request):
        request = replace(request, request_key=self._id("ignored"))
        return await super().open(s, customer_id, request)


class HidesWarnings(MemoryPlatform):
    async def load(self, s):
        return replace(await super().load(s), warnings=())


class NoReuse(MemoryPlatform):
    def _recent_invoice(self, shop, customer_id, method, quote):
        return None


class SeesForeignSubscriptions(MemoryPlatform):
    async def get(self, s, customer_id, subscription_id):
        row = self._shop(s).subscriptions.get(subscription_id)
        return row and row[1]


class SettlesTwice(MemoryPlatform):
    async def settle(self, s, payment_id, fact):
        row = self._shop(s).payments[payment_id]
        row.settlement = None
        row.payment = replace(row.payment, status="pending")
        return await super().settle(s, payment_id, fact)


class SwallowsFailures(MemoryPlatform):
    async def to_customer(self, s, customer_id, message, request_key):
        try:
            await super().to_customer(s, customer_id, message, request_key)
        except TemporaryFailure:
            self._shop(s).sent.append(Sent(customer_id, request_key, "lost"))


class LeaksPayments(MemoryPlatform):
    async def for_payer(self, s, payment_id, payer_tg_id):
        for shop in self._shops.values():
            row = shop.payments.get(payment_id)
            if row is not None:
                return row.payment
        return None


class TrialEveryTime(MemoryPlatform):
    async def start_trial(self, s, customer_id, request_key):
        shop = self._shop(s)
        for sub_id, (owner, _) in list(shop.subscriptions.items()):
            if owner == customer_id and (("start_trial", request_key) not in shop.once):
                del shop.subscriptions[sub_id]
        shop.customers[customer_id] = replace(shop.customers[customer_id], trial_used_at=None)
        return await super().start_trial(s, customer_id, request_key)


# Each entry: the broken fake, the contract it must fail, and a piece of the contract line where
# it fails (`failure_line`). Money contracts have their own list in test_contracts_money_mutants.
BROKEN = [
    (OpenTwice, "Payments.open_repeats_by_request_key", "request_key was checked again"),
    (NoReuse, "Payments.pending_invoice_is_reused_for_15_minutes", "again.id == first.id"),
    (HidesWarnings, "SettingsSource.invalid_stored_value_is_kept_with_a_warning", "trial.days"),
    (SeesForeignSubscriptions, "Subscriptions.foreign_subscription_is_invisible", "is None"),
    (SettlesTwice, "Payments.settle_extends_exactly_once", "again.repeated"),
    (SettlesTwice, "Payments.concurrent_settles_extend_once", "[False, True]"),
    (SwallowsFailures, "Outbox.temporary_failure_loses_nothing", "raises(TemporaryFailure)"),
    (LeaksPayments, "Payments.for_payer_finds_only_the_payers_payment", "is None"),
    (TrialEveryTime, "Subscriptions.trial_is_granted_once_per_customer", "raises(Conflict)"),
    (TrialEveryTime, "Subscriptions.concurrent_trials_grant_one", "len(refused) == 1"),
]


@pytest.mark.parametrize(
    "platform, contract, where",
    BROKEN,
    ids=lambda value: value.__name__ if isinstance(value, type) else None,
)
@pytest.mark.mutation
async def test_contract_catches_a_broken_implementation(platform, contract, where):
    with pytest.raises(AssertionError) as error:
        await CONTRACT[contract].run(MemoryHarness(platform()))
    line = failure_line(error.value)
    assert where in line, (line, str(error.value))


def test_fakes_module_exports():
    assert {"MemoryHarness", "MemoryPlatform"} <= set(fakes.__all__)
