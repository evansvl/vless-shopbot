"""The bot names why renewal is unavailable (ported from shipap 4085a2b).

Upstream test_entry_refresh_help.py checks this on its fake commerce; here the same checks run
on the port_reference fake, plus the real dispatcher for the four entry buttons.
"""

import asyncio

import pytest
from port_reference.test_dispatcher import callback_update, find_button, message_update, setup

from sunrise_core.errors import DomainError

AID = "9223372036854775700"

CAPACITY = "Лимит устройств требует проверки. Обратитесь в поддержку."
PRODUCT = "Тариф панели требует проверки. Обратитесь в поддержку."
ACCESS = "Доступ к подписке ограничен. Обратитесь в поддержку."
RETIRED = "Этот тариф больше не продаётся. Обратитесь в поддержку."
PENDING = "Изменения подключения выполняются. Дождитесь завершения операции."
GENERIC = "Не удалось проверить данные панели. Обновите подписку перед выбранным действием."


def tracked_setup():
    app, service, session = setup()
    original = service.dashboard
    reads = []

    def dashboard(account_id, *, refresh_panel=False, refresh_subscription_id=None):
        reads.append((refresh_panel, refresh_subscription_id))
        return original(account_id)

    service.dashboard = dashboard
    return app, service, session, reads


# The last two cases are regression guards: HEAD already showed the generic text for them.
@pytest.mark.parametrize(
    "error,sync,code,expected",
    [
        ("panel_capacity_unpriced", "fresh", "panel_capacity_unpriced", CAPACITY),
        ("panel_product_unverified", "fresh", "panel_product_unverified", PRODUCT),
        ("panel_access_restricted", "fresh", "panel_access_restricted", ACCESS),
        ("panel_sync_required", "pending", "panel_sync_required", PENDING),
        ("panel_sync_required", "stale", "panel_sync_required", GENERIC),
        (None, "stale", "panel_sync_required", GENERIC),
    ],
    ids=["capacity", "product", "access", "pending", "stale", "no-code"],
)
def test_blocked_renewal_names_the_actual_reason(error, sync, code, expected):
    async def run():
        app, service, _, reads = tracked_setup()
        sub = service.subscriptions[0]
        sub.update(
            panel_sync_state=sync, renewal_pricing_state="blocked", renewal_pricing_error=error
        )
        with pytest.raises(DomainError) as failure:
            await app.execute(
                "101", AID, "periods", {"sid": sub["id"], "intent": "renew"}, None, ""
            )
        assert failure.value.code == code
        assert failure.value.message == expected
        assert failure.value.status == 409
        assert reads == [(True, sub["id"])]

    asyncio.run(run())


def test_pending_sync_without_error_code_still_says_the_change_is_running():
    async def run():
        app, service, _, _ = tracked_setup()
        sub = service.subscriptions[0]
        sub.update(panel_sync_state="pending", renewal_pricing_state="blocked")
        with pytest.raises(DomainError) as failure:
            await app.execute(
                "101", AID, "periods", {"sid": sub["id"], "intent": "renew"}, None, ""
            )
        assert failure.value.code == "panel_sync_required"
        assert failure.value.message == PENDING

    asyncio.run(run())


async def open_button(app, session, label):
    await app.dispatcher.feed_update(app.bot, message_update())
    await app.dispatcher.feed_update(app.bot, callback_update(find_button(session, "Подписки")))
    if label == "Докупить устройство":
        await app.dispatcher.feed_update(
            app.bot, callback_update(find_button(session, "Устройства"))
        )
    return find_button(session, label)


@pytest.mark.parametrize(
    "label,product,error,expected",
    [
        ("Продлить", "standard", "panel_capacity_unpriced", CAPACITY),
        ("Повысить тариф", "standard", "panel_product_unverified", PRODUCT),
        ("Понизить тариф", "universal", "panel_access_restricted", ACCESS),
        ("Докупить устройство", "standard", "panel_capacity_unpriced", CAPACITY),
    ],
    ids=["renew", "upgrade", "downgrade", "devices"],
)
def test_entry_buttons_show_the_reason_on_the_error_screen(label, product, error, expected):
    async def run():
        app, service, session = setup()
        sub = service.subscriptions[0]
        sub.update(product_id=product)
        token = await open_button(app, session, label)
        sub.update(
            panel_sync_state="fresh", renewal_pricing_state="blocked", renewal_pricing_error=error
        )
        quotes = [call for call in service.calls if call[0] == "quote"]
        await app.dispatcher.feed_update(app.bot, callback_update(token))
        text = session.calls[-1].text
        assert "Действие не выполнено" in text
        assert expected in text
        assert GENERIC not in text
        assert [call for call in service.calls if call[0] == "quote"] == quotes
        assert find_button(session, "Главное меню")

    asyncio.run(run())


@pytest.mark.parametrize(
    "label,product",
    [
        ("Продлить", "standard"),
        ("Повысить тариф", "standard"),
        ("Понизить тариф", "universal"),
        ("Докупить устройство", "standard"),
    ],
    ids=["renew", "upgrade", "downgrade", "devices"],
)
def test_entry_buttons_name_a_retired_tariff(label, product):
    # Our deviation from upstream: a tariff that is no longer sold gets its own reason.
    async def run():
        app, service, session = setup()
        sub = service.subscriptions[0]
        sub.update(product_id=product)
        token = await open_button(app, session, label)
        sub.update(
            panel_sync_state="fresh",
            renewal_pricing_state="blocked",
            renewal_pricing_error="panel_product_unavailable",
        )
        await app.dispatcher.feed_update(app.bot, callback_update(token))
        text = session.calls[-1].text
        assert "Действие не выполнено" in text
        assert RETIRED in text
        assert not any(call[0] == "quote" for call in service.calls)

    asyncio.run(run())
