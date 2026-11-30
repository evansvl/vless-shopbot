"""Customer entry refresh, help warnings and node news without DB or network (ported from shipap tests/bot/test_entry_refresh_help.py at cbcea3b).

Adapted: imports point at the local port_reference helpers. The renewal-error wording of the later
upstream version is covered by tests/test_shipap_renewal_errors_bot.py and is not repeated here.
The "history" case of the local-projection parametrization is a strict xfail: the payment history
screen («История платежей») was removed from our build and is due back (docs/shipap-borrow.md, К32).
Our build removed the server-news and notification-inbox screens (docs/ai/NOTIFICATIONS.md, migration
shop_0022), so:
- test_malformed_notification_actions_are_ignored and
  test_node_news_only_renders_safe_feed_without_notification_delivery are dropped;
- the notification renewal test keeps only the renewal_offer half: the inbox action that produced the
  callback no longer exists, so the test starts from the same renewal_offer action and data.
"""

import asyncio
import html

import pytest

from .test_dispatcher import setup

AID = "9223372036854775700"


def tracked_setup():
    app, service, session = setup()
    original = service.dashboard
    reads = []

    def dashboard(account_id, *, refresh_panel=False, refresh_subscription_id=None):
        reads.append((refresh_panel, refresh_subscription_id))
        return original(account_id)

    service.dashboard = dashboard
    return app, service, session, reads


def test_subscriptions_entry_refreshes_once_and_reuses_single_target():
    async def run():
        app, service, session, reads = tracked_setup()
        await app.execute("101", AID, "subscriptions", {}, None, "")
        assert reads == [(True, None)]
        assert html.escape(service.subscriptions[0]["name"]) in session.calls[-1].text

    asyncio.run(run())


def test_selected_subscription_entry_refreshes_only_that_target():
    async def run():
        app, service, _, reads = tracked_setup()
        sid = service.subscriptions[0]["id"]
        await app.execute("101", AID, "subscription", {"sid": sid}, None, "")
        assert reads == [(True, sid)]

    asyncio.run(run())


@pytest.mark.parametrize(
    "action",
    (
        pytest.param(
            "history",
            marks=pytest.mark.xfail(strict=True, reason="«История платежей» вернётся (shipap-borrow К32)"),
        ),
        "bonuses",
        "connect",
        "connection_platform",
    ),
)
def test_other_customer_actions_read_local_projection_without_panel_refresh(action):
    async def run():
        app, service, _, reads = tracked_setup()
        sid = service.subscriptions[0]["id"]
        await app.execute("101", AID, action, {"sid": sid}, None, "")
        assert reads and all(refresh is False for refresh, _ in reads)

    asyncio.run(run())


def test_profile_entry_requests_authoritative_panel_refresh():
    async def run():
        app, _, _, reads = tracked_setup()
        await app.execute("101", AID, "profile", {}, None, "")
        assert reads == [(True, None)]

    asyncio.run(run())


@pytest.mark.parametrize("due", (True, False, None))
def test_help_warning_uses_server_indicator_only(due):
    async def run():
        app, service, session, _ = tracked_setup()
        sub = service.subscriptions[0]
        sub.update(connection_help_due=due, expires_at="2037-01-01T00:00:00Z")
        await app.execute("101", AID, "subscription", {"sid": sub["id"]}, None, "")
        text = session.calls[-1].text
        assert ("первого подключения пока нет" in text) is (due is True)
        assert ("Откройте инструкцию подключения" in text) is (due is True)

    asyncio.run(run())


def test_start_reads_no_dashboard_or_push():
    async def run():
        app, service, _, reads = tracked_setup()
        await app.main("101", {"id": AID, "email_verified": False})
        assert reads == []
        assert not any(call[0] == "notify" for call in service.calls)

    asyncio.run(run())


def test_deleted_subscription_notice_and_archived_agreement_have_no_active_target_actions():
    async def run():
        app, service, session, _ = tracked_setup()
        service.subscriptions = []
        original = service.dashboard
        sid = "archived-test"
        service.dashboard = lambda *args, **kwargs: (
            original(*args, **kwargs)
            | {
                "subscription_deletion_notices": [
                    {
                        "subscription_id": sid,
                        "name": "Удалённая подписка",
                        "deleted_at": "2026-10-11T12:00:00Z",
                        "reason": "manual_panel",
                    }
                ],
                "archived_subscription_agreements": [
                    {
                        "subscription_id": sid,
                        "name": "Удалённая подписка",
                        "recurring": {
                            "state": "active",
                            "amount": "100.00",
                            "currency": "RUB",
                            "next_charge_at": None,
                        },
                    }
                ],
            }
        )
        await app.execute("101", AID, "subscriptions", {}, None, "")
        assert "Подписка была удалена" in session.calls[-1].text
        buttons = [b for row in session.calls[-1].reply_markup.inline_keyboard for b in row]
        assert any("Автопродление удалённых подписок" in b.text for b in buttons)
        await app.execute("101", AID, "archived_agreement", {"sid": sid}, None, "")
        assert "100,00" in session.calls[-1].text
        assert not any(
            "Продлить" in b.text or "Устройства" in b.text
            for row in session.calls[-1].reply_markup.inline_keyboard
            for b in row
        )
        await app.execute("101", AID, "cancel_confirm", {"sid": sid}, None, "")
        assert "Подтвердить отмену" in str(session.calls[-1].reply_markup)
        await app.execute("101", AID, "cancel", {"sid": sid}, None, "")
        assert ("cancel", AID, sid) in service.calls
        buttons = [b for row in session.calls[-1].reply_markup.inline_keyboard for b in row]
        destination = app.actions[next(b.callback_data for b in buttons if "Подписки" in b.text)]
        assert destination.action == "subscriptions"

    asyncio.run(run())


def test_notification_renewal_action_uses_authoritative_offer_and_normal_order_confirmation():
    async def run():
        app, service, session, reads = tracked_setup()
        sid = service.subscriptions[0]["id"]
        # Upstream reached this action through the removed notification inbox.
        action = app.actions[
            app.button(
                "101", "Продлить выбранную подписку", "renewal_offer", sid=sid, quote_id="saved-quote"
            ).callback_data
        ]
        assert action.action == "renewal_offer"
        assert action.data == {"sid": sid, "quote_id": "saved-quote"}
        offers = []

        def offer(account_id, target, *, quote_id=None):
            offers.append((account_id, target, quote_id))
            return service.quote(
                account_id, product_id="standard", action="renew", subscription_id=sid, bonus_amount="0.00"
            ) | {
                "period_days": 90,
                "total": "123.45",
                "devices_limit": 7,
                "selected_secondary": {"source": "renewal_campaign", "percent": "20"},
            }

        service.renewal_offer = offer
        await app.execute("101", AID, action.action, action.data, None, "")
        assert offers == [(AID, sid, "saved-quote")]
        assert "90 дней" in session.calls[-1].text
        assert "123,45" in session.calls[-1].text
        assert "Кампания продления: 20%" in session.calls[-1].text
        assert not any(call[0] == "create" for call in service.calls)
        assert all(refresh is False for refresh, _ in reads)

    asyncio.run(run())


def test_first_connection_and_finite_traffic_use_server_projection_and_clear_unknown_warning():
    async def run():
        app, service, session, _ = tracked_setup()
        sub = service.subscriptions[0]
        sub.update(
            connection_help_due=False,
            ever_connected=True,
            first_connected_at="2026-10-11T12:00:00Z",
            traffic_progress_percent="81.5",
            traffic_warning=True,
        )
        await app.execute("101", AID, "subscription", {"sid": sub["id"]}, None, "")
        assert "Первое подключение подтверждено" in session.calls[-1].text
        assert "81.5%" in session.calls[-1].text
        assert "Лимит трафика почти исчерпан" in session.calls[-1].text
        assert "первого подключения пока нет" not in session.calls[-1].text
        sub.update(
            ever_connected=False,
            first_connected_at=None,
            traffic_progress_percent=None,
            traffic_warning=False,
        )
        await app.execute("101", AID, "subscription", {"sid": sub["id"]}, None, "")
        assert "Первое подключение подтверждено" not in session.calls[-1].text
        assert "Лимит трафика почти исчерпан" not in session.calls[-1].text
        assert "81.5%" not in session.calls[-1].text

    asyncio.run(run())


@pytest.mark.parametrize(
    "action,intent",
    [("periods", "renew"), ("products", "upgrade"), ("products", "downgrade"), ("device_quote", "devices")],
)
def test_operation_entry_refreshes_selected_subscription_before_choices(action, intent):
    async def run():
        app, service, session, reads = tracked_setup()
        original = service.dashboard
        sid = service.subscriptions[0]["id"]

        def dashboard(account_id, **kwargs):
            result = original(account_id, **kwargs)
            if kwargs.get("refresh_panel"):
                service.subscriptions[0].update(product_id="universal", devices_limit=9)
            return result

        service.dashboard = dashboard
        await app.execute(
            "101", AID, action, {"sid": sid, "intent": intent, "product_id": "standard"}, None, ""
        )
        assert reads == ([(True, sid), (False, None)] if action == "device_quote" else [(True, sid)])
        if action == "periods":
            assert "Универсальный" in session.calls[-1].text
        if intent == "upgrade":
            assert "Стандартный" not in session.calls[-1].text
        if action == "device_quote":
            choices = [item.data for item in app.actions.values() if item.data.get("intent") == "devices"]
            assert choices and all(value["product_id"] == "universal" for value in choices)

    asyncio.run(run())


def test_operation_entry_rejects_failed_panel_refresh_without_stale_choices():
    from sunrise_core.errors import DomainError

    async def run():
        app, service, _, reads = tracked_setup()
        service.subscriptions[0].update(panel_sync_state="stale", renewal_pricing_state="blocked")
        sid = service.subscriptions[0]["id"]
        with pytest.raises(DomainError) as failure:
            await app.execute(
                "101", AID, "periods", {"sid": sid, "intent": "renew", "product_id": "standard"}, None, ""
            )
        assert failure.value.code == "panel_sync_required"
        assert reads == [(True, sid)]

    asyncio.run(run())
