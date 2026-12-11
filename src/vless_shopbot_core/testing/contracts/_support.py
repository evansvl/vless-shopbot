"""Registry of contracts and the helpers they share."""

from __future__ import annotations

import itertools
import traceback
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ...models import (
    Customer,
    Payment,
    PaymentFact,
    PaymentRequest,
    Quote,
    QuoteRequest,
    Settlement,
    ShopScope,
    TariffGroup,
    TariffOption,
    TgUser,
    WithdrawalRequest,
)
from ...ports import Backends, Referrals
from .harness import Harness

ContractFn = Callable[[Harness], Awaitable[None]]


@dataclass(frozen=True)
class Contract:
    """One contract test: the port it checks and an async function taking a harness."""

    port: str
    name: str
    run: ContractFn

    @property
    def id(self) -> str:
        return f"{self.port}.{self.name}"


class NotApplicable(Exception):
    """The implementation lacks the capability or harness hook the contract needs.

    A test runner reports it as skipped; `memory` never raises it.
    """


REGISTRY: list[Contract] = []


def contract(port: str) -> Callable[[ContractFn], ContractFn]:
    def register(fn: ContractFn) -> ContractFn:
        REGISTRY.append(Contract(port=port, name=fn.__name__, run=fn))
        return fn

    return register


class Raised:
    value: BaseException | None = None


@contextmanager
def raises(*expected: type[BaseException]) -> Iterator[Raised]:
    """Like `pytest.raises`, without pytest in the package."""
    caught = Raised()
    try:
        yield caught
    except expected as error:
        caught.value = error
        return
    names = ", ".join(e.__name__ for e in expected)
    raise AssertionError(f"expected {names}, nothing was raised")


def failure_line(error: BaseException) -> str:
    """The contract's own source line where `error` came from; "" if none.

    Lets a test of a deliberately broken implementation check that the contract failed at the
    rule it is about, not somewhere on the way there.
    """
    here = Path(__file__).parent
    frames = [
        frame
        for frame in traceback.extract_tb(error.__traceback__)
        if Path(frame.filename).parent == here and Path(frame.filename).name != "_support.py"
    ]
    return (frames[-1].line or "") if frames else ""


_tg_ids = itertools.count(500_000_001)
_updates = itertools.count(1)


def key(s: ShopScope, step: str = "") -> str:
    """A fresh request key of the form tg:<bot_id>:<update_id>[:step]."""
    value = f"tg:{s.bot_id}:{next(_updates)}"
    return f"{value}:{step}" if step else value


def new_tg_id() -> int:
    return next(_tg_ids)


async def customer(
    h: Harness,
    s: ShopScope,
    tg_id: int | None = None,
    *,
    accept: bool = True,
    start: str | None = None,
) -> Customer:
    """A customer of the shop through `Customers.touch`; accepts the terms unless told not to."""
    b = h.backends(s)
    user = TgUser(id=tg_id or new_tg_id(), username="example_user", first_name="Example")
    found = await b.customers.touch(s, user, start)
    if accept:
        docs = await b.legal.current(s)
        assert docs is not None, "the standard shop publishes its documents"
        found = await b.customers.accept_terms(s, found.id, docs)
    return found


async def capability(h: Harness, s: ShopScope, name: str) -> None:
    if name not in await h.backends(s).catalog.capabilities(s):
        raise NotApplicable(f"no capability {name}")


async def first_option(
    b: Backends, s: ShopScope, customer_id: str
) -> tuple[TariffGroup, TariffOption]:
    tariffs = await b.catalog.tariffs(s, customer_id, "new", None)
    assert tariffs, "the standard shop sells new subscriptions"
    lowest = min(tariffs, key=lambda t: t.tier_level)
    return lowest, lowest.options[0]


async def new_quote(b: Backends, s: ShopScope, customer_id: str, **fields) -> Quote:
    tariff, option = await first_option(b, s, customer_id)
    request = QuoteRequest(purpose="new", option_id=option.id, tariff_id=tariff.id, **fields)
    return await b.catalog.quote(s, customer_id, request)


async def renew_quote(b: Backends, s: ShopScope, customer_id: str, subscription_id: str) -> Quote:
    sub = await b.subscriptions.get(s, customer_id, subscription_id)
    assert sub is not None
    tariffs = await b.catalog.tariffs(s, customer_id, "renew", subscription_id)
    assert tariffs, "a subscription on an active tariff can be renewed"
    option = tariffs[0].options[0]
    request = QuoteRequest(purpose="renew", option_id=option.id, subscription_id=subscription_id)
    return await b.catalog.quote(s, customer_id, request)


def fact(payment: Payment, at: datetime, charge: str | None = None) -> PaymentFact:
    """The confirmation a provider or Telegram would send for this payment."""
    if payment.method == "stars":
        return PaymentFact(
            source="stars",
            paid_at=at,
            amount_stars=payment.amount_stars,
            tg_charge_id=charge or f"stxExampleCharge{payment.id}",
        )
    return PaymentFact(
        source="merchant",
        paid_at=at,
        amount_kop=payment.amount_kop,
        provider_payment_id=f"example-provider-{payment.id}",
    )


async def open_payment(
    b: Backends, s: ShopScope, c: Customer, quote: Quote, method: str = "merchant"
) -> Payment:
    methods = await b.merchant.methods(s)
    request = PaymentRequest(
        request_key=key(s),
        quote_id=quote.id,
        method=method,
        merchant_method=methods[0].id if method == "merchant" and methods else None,
    )
    return await b.payments.open(s, c.id, request)


async def buy(
    h: Harness, s: ShopScope, c: Customer, method: str = "merchant"
) -> tuple[Payment, Settlement]:
    """A new subscription paid by merchant link or stars and settled."""
    b = h.backends(s)
    quote = await new_quote(b, s, c.id, method=method)  # a stars order is priced in stars
    payment = await open_payment(b, s, c, quote, method)
    settlement = await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))
    assert settlement.subscription_id is not None
    return payment, settlement


NO_DETAILS_SEEN = datetime(2000, 1, 1, tzinfo=UTC)
"""`details_seen` for a method without saved details: the port refuses the request anyway."""


async def withdraw(
    referrals: Referrals,
    s: ShopScope,
    customer_id: str,
    method: str,
    amount_kop: int,
    request_key: str,
) -> WithdrawalRequest:
    """`request_withdrawal` with `details_seen` of the details saved now, as the bot passes the
    details of its confirm screen (row 3.11)."""
    seen = {h.method: h.updated_at for h in await referrals.payout_details(s, customer_id)}
    details_seen = seen.get(method, NO_DETAILS_SEEN)
    return await referrals.request_withdrawal(
        s,
        customer_id,
        method,
        amount_kop,
        details_seen,
        request_key,
    )
