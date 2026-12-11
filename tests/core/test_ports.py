"""Порты и модели ядра: сборка `Backends` из фальшивых реализаций и инварианты моделей (план 3.2)."""

import dataclasses
import inspect
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from vless_shopbot_core import ports
from vless_shopbot_core.errors import (
    Conflict,
    DomainError,
    InsufficientFunds,
    NotFound,
    SettingsInvalid,
    Stale,
    TemporaryFailure,
)
from vless_shopbot_core.models import (
    BalanceAccount,
    BotHandle,
    Button,
    FieldError,
    InvoiceState,
    LedgerPage,
    LegalDocument,
    LegalSet,
    LoadedSettings,
    Outgoing,
    OwnerEvent,
    PaymentCheck,
    Promo,
    Quote,
    QuoteRequest,
    SalesStatus,
    Settlement,
    ShopScope,
    Ticket,
    TopupRequest,
)

T0 = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
SCOPE = ShopScope(shop_id="shop-1", bot_id="shop", bot_code="k7m2x9", tg_bot_id=7000000001)
KEY = "tg:shop:1001"


def document(kind, version=1):
    return LegalDocument(
        id=f"{kind}-{version}",
        kind=kind,
        version=version,
        url=f"https://vpn.example/legal/{kind}",
        effective_at=T0,
        template_version=1,
        conditions_hash="c0ffee",
    )


class FakeShop:
    """Один объект со всеми методами всех портов «Example VPN» (@example_vpn_bot)."""

    def __init__(self):
        self.sent = []

    async def resolve(self, bot_id):
        return BotHandle(scope=SCOPE, token="123456:fake-token-for-tests", active=True)

    async def load(self, s):
        return {"brand": {"name": "Example VPN"}}

    async def revision(self, s):
        return "r1"

    async def form(self):
        return {}

    async def save(self, patch, actor):
        raise SettingsInvalid([FieldError("brand.name", "required", "Укажите название.")])

    async def current(self, s):
        return LegalSet(terms=document("terms"), policy=document("policy"))

    async def status(self, s):
        return SalesStatus(can_sell_new=True, can_renew=True, merchant_ok=True, stars_ok=False)

    async def touch(self, s, user, start):
        raise NotImplementedError

    async def accept_terms(self, s, customer_id, docs):
        raise NotImplementedError

    async def set_receipt_email(self, s, customer_id, email):
        return None

    async def capabilities(self, s):
        return frozenset({"promos", "referrals"})

    async def tariffs(self, s, customer_id, purpose, subscription_id):
        return []

    async def trial(self, s, customer_id):
        return None

    async def quote(self, s, customer_id, request):
        return Quote(
            id="q1",
            request=request,
            kind="purchase",
            tariff_id="t1",
            lines=(),
            total_kop=19900,
            expires_at=T0 + timedelta(minutes=15),
            grants_days=30,
        )

    async def list(self, s, customer_id):
        return []

    async def get(self, s, customer_id, subscription_id):
        return None

    async def connection(self, s, customer_id, subscription_id):
        raise NotFound()

    async def start_trial(self, s, customer_id, request_key):
        raise NotImplementedError

    async def request_new_link(self, s, customer_id, subscription_id, request_key):
        return None

    async def claim(self, s, customer_id, old_link, request_key):
        raise NotImplementedError

    async def profile(self, s, customer_id):
        raise NotImplementedError

    async def active(self, s, customer_id):
        return None

    async def activate(self, s, customer_id, code):
        raise NotImplementedError

    async def apply_days(self, s, customer_id, code, subscription_id, request_key):
        raise NotImplementedError

    async def info(self, s, customer_id):
        raise NotImplementedError

    async def payout_details(self, s, customer_id):
        return []

    async def save_payout_details(self, s, customer_id, method, details):
        raise NotImplementedError

    async def withdrawal(self, s, customer_id):
        return None

    async def request_withdrawal(
        self, s, customer_id, method, amount_kop, details_seen, request_key
    ):
        raise InsufficientFunds(amount_kop)

    async def cancel_withdrawal(self, s, customer_id, withdrawal_id, request_key):
        raise Stale()

    async def account(self, s, customer_id):
        return BalanceAccount(balance_kop=5000)

    async def history(self, s, customer_id, cursor=None, limit=10):
        return LedgerPage(entries=())

    async def topup(self, s, customer_id, request):
        raise NotImplementedError

    async def pay(self, s, customer_id, quote_id, request_key):
        return Settlement(
            payment_id="p1", state="applied", kind="purchase", grant_end=T0 + timedelta(days=30)
        )

    async def then_paid(self, s, customer_id, topup_id):
        return None

    async def open(self, s, customer_id, request):
        raise NotImplementedError

    async def redeem(self, s, customer_id, quote_id, request_key):
        return Settlement(payment_id="p2", state="applied", kind="purchase")

    async def for_payer(self, s, payment_id, payer_tg_id):
        return None

    async def settle(self, s, payment_id, fact):
        raise NotImplementedError

    async def mark_refunded(self, s, payment_id, tg_charge_id):
        raise NotImplementedError

    async def claim_stars_invoice(self, s, payment_id):
        return True

    async def release_stars_invoice(self, s, payment_id):
        return None

    async def stars_invoice_sent(self, s, payment_id):
        return None

    async def methods(self, s):
        return []

    async def request_invoice(self, s, payment_id, notice):
        return InvoiceState(status="preparing")

    async def request_check(self, s, payment_id):
        return PaymentCheck(status="checking")

    async def request_sync(self, s, subscription_id):
        return None

    async def devices(self, s, subscription):
        return []

    async def remove_devices(self, s, subscription, hwids, bulk, request_key):
        return "done"

    async def to_customer(self, s, customer_id, message, request_key):
        self.sent.append((customer_id, message.text, request_key))

    async def to_owner(self, s, event, request_key):
        self.sent.append(("owner", event.kind, request_key))

    async def schedule(self, s, job):
        return None

    def now(self):
        return T0

    async def open_or_append(self, s, customer_id, text, file_id, request_key):
        raise NotImplementedError

    async def tickets(self, s, customer_id):
        return []


REQUIRED = [f.name for f in dataclasses.fields(ports.Backends) if f.default is dataclasses.MISSING]
BACKEND_PORTS = [ports._PORT_TYPES[f.name] for f in dataclasses.fields(ports.Backends)]


def backends(shop, **changes):
    return ports.Backends(**({name: shop for name in REQUIRED} | changes))


async def test_backends_from_fakes():
    shop = FakeShop()
    built = backends(shop, promos=shop, referrals=shop)
    assert built.clock.now().tzinfo is not None
    assert (await built.balance.account(SCOPE, "c1")).balance_kop == 5000
    assert (await built.legal.current(SCOPE)).refund_url == "https://vpn.example/legal/terms#refund"
    quote = await built.catalog.quote(SCOPE, "c1", QuoteRequest(purpose="new", option_id="o1"))
    assert quote.total_kop == 19900
    assert (await built.payments.redeem(SCOPE, "c1", "q1", KEY)).state == "applied"
    with pytest.raises(InsufficientFunds) as error:
        await built.referrals.request_withdrawal(
            SCOPE, "c1", "sbp", 50000, datetime(2026, 1, 1, tzinfo=UTC), KEY
        )
    assert error.value.shortfall_kop == 50000


def test_optional_ports_default_to_none_and_required_come_first():
    built = backends(FakeShop())
    assert built.promos is None and built.referrals is None and built.extras is None
    names = [f.name for f in dataclasses.fields(ports.Backends)]
    assert names[: len(REQUIRED)] == REQUIRED
    assert set(names) - set(REQUIRED) == {"promos", "referrals", "extras"}
    with pytest.raises(dataclasses.FrozenInstanceError):
        built.clock = FakeShop()


def test_backends_name_the_missing_methods():
    class NoBalance(FakeShop):
        pay = None

    with pytest.raises(TypeError, match=r"Backends.balance не подходит к Balance: нет метода pay"):
        backends(FakeShop(), balance=NoBalance())
    with pytest.raises(TypeError, match="Backends.promos"):
        backends(FakeShop(), promos=object())


def test_backends_compare_parameter_names():
    class Swapped(FakeShop):
        async def for_payer(self, s, payer_tg_id, payment_id):
            return None

    class Catchall(FakeShop):
        async def claim(self, s, customer_id, *args):
            raise NotImplementedError

    class RequiredExtra(FakeShop):
        async def tickets(self, s, customer_id, status):
            return []

    class OptionalExtra(FakeShop):
        async def tickets(self, s, customer_id, status=None, **filters):
            return []

    with pytest.raises(TypeError, match=r"for_payer\(s, payer_tg_id, payment_id\)"):
        backends(FakeShop(), payments=Swapped())
    with pytest.raises(TypeError, match=r"Backends.subscriptions .*claim"):
        backends(FakeShop(), subscriptions=Catchall())
    with pytest.raises(TypeError, match="tickets"):
        backends(FakeShop(), support_desk=RequiredExtra())
    backends(FakeShop(), support_desk=OptionalExtra())


def test_method_names_do_not_repeat_between_ports():
    seen = {}
    for port in BACKEND_PORTS:
        for name in ports._methods(port):
            assert name not in seen, (name, seen.get(name), port.__name__)
            seen[name] = port.__name__


def test_every_port_method_is_documented_with_a_reference():
    # OperationsQueue переехал из vless_shopbot_core без изменений (план 3.5), его методы описаны там.
    for name in sorted(set(ports.__all__) - {"Backends", "OperationsQueue"}):
        port = getattr(ports, name)
        methods = [
            m
            for m, value in vars(port).items()
            if inspect.isfunction(value) and not m.startswith("_")
        ]
        assert methods, name
        for method in methods:
            doc = inspect.getdoc(getattr(port, method)) or ""
            assert "\n" not in doc and ("план" in doc or "spec" in doc), (name, method)


def test_creating_methods_take_a_request_key():
    creating = {
        ("Subscriptions", "start_trial"),
        ("Subscriptions", "request_new_link"),
        ("Subscriptions", "claim"),
        ("Promos", "apply_days"),
        ("Referrals", "request_withdrawal"),
        ("Referrals", "cancel_withdrawal"),
        ("Balance", "pay"),
        ("Payments", "redeem"),
        ("Outbox", "to_customer"),
        ("Outbox", "to_owner"),
        ("SupportDesk", "open_or_append"),
        ("PanelBackend", "remove_devices"),
    }
    for port_name, method in creating:
        parameters = inspect.signature(getattr(getattr(ports, port_name), method)).parameters
        assert list(parameters)[-1] == "request_key", (port_name, method)


def test_models_are_frozen():
    with pytest.raises(dataclasses.FrozenInstanceError):
        SCOPE.shop_id = "other"


@pytest.mark.parametrize("value", [Decimal("199.00"), 199.0, True, "19900"])
def test_kopecks_and_stars_are_int(value):
    request = QuoteRequest(purpose="new", option_id="o1")
    common = dict(id="q", request=request, kind="purchase", tariff_id="t", lines=(), expires_at=T0)
    with pytest.raises(TypeError, match="total_kop"):
        Quote(total_kop=value, **common)
    with pytest.raises(TypeError, match="total_stars"):
        Quote(total_kop=100, total_stars=value, **common)


def test_times_are_aware():
    with pytest.raises(ValueError, match="часового пояса"):
        Settlement(
            payment_id="p", state="applied", kind="renewal", grant_end=datetime(2026, 12, 30)
        )


def test_quote_request_needs_what_its_purpose_needs():
    QuoteRequest(purpose="new", option_id="o1")
    QuoteRequest(purpose="renew", option_id="o1", subscription_id="s1", extra_devices=2)
    QuoteRequest(purpose="change", tariff_id="t2", subscription_id="s1")
    QuoteRequest(purpose="extra_devices", subscription_id="s1", extra_devices=1)
    for bad in (
        dict(purpose="new"),
        dict(purpose="new", option_id="o1", subscription_id="s1"),
        dict(purpose="renew", option_id="o1"),
        dict(purpose="change", subscription_id="s1"),
        dict(purpose="change", tariff_id="t2", option_id="o1", subscription_id="s1"),
        dict(purpose="extra_devices", subscription_id="s1"),
        dict(purpose="extra_devices", option_id="o1", subscription_id="s1", extra_devices=1),
    ):
        with pytest.raises(ValueError):
            QuoteRequest(**bad)


def test_model_rules():
    with pytest.raises(ValueError):
        Button(text="Оплатить")
    with pytest.raises(ValueError):
        Button(text="Оплатить", callback_data="a:pay:1", url="https://pay.example")
    with pytest.raises(ValueError):
        Button(text="Скопировать", url="https://pay.example", copy_text="example")
    assert Button(text="Скопировать", copy_text="https://t.me/example").copy_text
    assert Button(text="Скопировать", copy_text="x" * 256).copy_text
    for wrong in ("", "x" * 257):  # Bot API CopyTextButton takes 1-256 characters
        with pytest.raises(ValueError):
            Button(text="Скопировать", copy_text=wrong)
    with pytest.raises(ValueError):
        InvoiceState(status="preparing", url="https://pay.example")
    with pytest.raises(ValueError):
        PaymentCheck(status="paid")
    with pytest.raises(ValueError):
        PaymentCheck(
            status="unpaid", settlement=Settlement(payment_id="p", state="pending", kind="renewal")
        )
    with pytest.raises(ValueError):
        BalanceAccount(balance_kop=-1)
    with pytest.raises(ValueError):
        TopupRequest(request_key=KEY, amount_kop=0, method="stars")
    with pytest.raises(ValueError):
        LegalSet(terms=document("policy"), policy=document("terms"))
    handle = BotHandle(scope=SCOPE, token="123456:fake-token-for-tests", active=True)
    assert "fake-token" not in repr(handle)


def test_errors():
    assert issubclass(Stale, Conflict) and issubclass(Conflict, DomainError)
    assert not issubclass(TemporaryFailure, DomainError)
    assert NotFound().status == 404
    with pytest.raises(ValueError):
        InsufficientFunds(0)
    invalid = SettingsInvalid([FieldError("brand.name", "required", "Укажите название.")])
    assert invalid.status == 400 and invalid.errors[0].path == "brand.name"


class KeyedShop(FakeShop):
    """Фальшивая реализация с ключами повтора: результат запоминается по паре (метод, ключ)."""

    def __init__(self):
        super().__init__()
        self.done = {}

    def once(self, method, request_key, make):
        key = (method, request_key)
        if key not in self.done:
            self.done[key] = make()
        return self.done[key]

    async def to_customer(self, s, customer_id, message, request_key):
        self.once("to_customer", request_key, lambda: self.sent.append((customer_id, message.text)))

    async def to_owner(self, s, event, request_key):
        self.once("to_owner", request_key, lambda: self.sent.append(("owner", event.kind)))

    async def open_or_append(self, s, customer_id, text, file_id, request_key):
        seq = len(self.done) + 1
        return self.once(
            "open_or_append",
            request_key,
            lambda: Ticket(
                id=f"t{seq}",
                seq=seq,
                status="open",
                created_at=T0,
                last_message_at=T0,
                just_opened=True,
            ),
        )


async def test_request_key_is_unique_per_method_and_suffixed_within_one_update():
    shop = KeyedShop()
    built = backends(shop)
    await built.outbox.to_customer(SCOPE, "c1", Outgoing(text="Оплата получена"), KEY + ":paid")
    await built.outbox.to_customer(SCOPE, "c1", Outgoing(text="Подписка готова"), KEY + ":ready")
    await built.outbox.to_owner(
        SCOPE, OwnerEvent(kind="support_ticket", subject_id="t1"), KEY + ":paid"
    )
    # Telegram повторил обновление после 500: те же вызовы ничего не добавляют.
    await built.outbox.to_customer(SCOPE, "c1", Outgoing(text="Оплата получена"), KEY + ":paid")
    await built.outbox.to_customer(SCOPE, "c1", Outgoing(text="Подписка готова"), KEY + ":ready")
    assert shop.sent == [
        ("c1", "Оплата получена"),
        ("c1", "Подписка готова"),
        ("owner", "support_ticket"),
    ]
    first = await built.support_desk.open_or_append(SCOPE, "c1", "Не подключается", None, KEY)
    repeat = await built.support_desk.open_or_append(SCOPE, "c1", "Не подключается", None, KEY)
    assert repeat is first


def test_settlement_without_payment_only_for_downgrade():
    Settlement(payment_id=None, state="applied", kind="downgrade")
    Settlement(payment_id="p1", state="pending", kind="renewal")
    Settlement(payment_id="p2", state="applied", kind="topup")
    with pytest.raises(TypeError):
        Settlement(payment_id="p1", state="applied")
    with pytest.raises(ValueError):
        Settlement(payment_id="p2", state="applied", kind="topup", subscription_id="s1")
    with pytest.raises(ValueError):
        Settlement(payment_id=None, state="applied", kind="upgrade")
    with pytest.raises(ValueError):
        Settlement(payment_id="p1", state="applied", kind="downgrade")
    with pytest.raises(ValueError):
        Settlement(payment_id=None, state="pending", kind="downgrade")


def test_promo_carries_what_it_grants():
    Promo(code="EXAMPLE7", reward_type="free_days", reward_days=7, tariff_id="base")
    Promo(code="EXAMPLE10", reward_type="percent", percent=10)
    Promo(code="EXAMPLE100", reward_type="fixed", amount_kop=10_000)
    for bad in (
        dict(reward_type="free_days", reward_days=7),
        dict(reward_type="free_days", tariff_id="base"),
        dict(reward_type="percent"),
        dict(reward_type="percent", percent=101),
        dict(reward_type="fixed", amount_kop=0),
    ):
        with pytest.raises(ValueError):
            Promo(code="EXAMPLEBAD", **bad)


def test_loaded_settings_default_to_no_warnings():
    loaded = LoadedSettings(settings={"brand": {"name": "Example VPN"}})
    assert loaded.warnings == ()


def test_keyboard_builds_a_copy_button():
    from vless_shopbot_core.middleware import UpdateContext

    markup = UpdateContext.keyboard(
        [[Button(text="Скопировать", copy_text="https://t.me/example")]]
    )
    assert markup is not None
    [[button]] = markup.inline_keyboard
    assert button.copy_text is not None and button.copy_text.text == "https://t.me/example"
    assert button.callback_data is None and button.url is None
