import pytest
from port_reference.test_dispatcher import setup


@pytest.mark.parametrize("expires", ["2030-01-01T00:00:00Z", "2020-01-01T00:00:00Z"])
async def test_existing_subscription_has_no_second_purchase_button(expires):
    app, commerce, session = setup()
    commerce.subscriptions[0]["expires_at"] = expires
    sid = commerce.subscriptions[0]["id"]
    await app.execute("101", "9223372036854775700", "subscription", {"sid": sid}, None, "")
    labels = [
        button.text for row in session.calls[-1].reply_markup.inline_keyboard for button in row
    ]
    assert not any("Добавить подписку" in label for label in labels)
    assert any("Продлить" in label for label in labels)
    assert all(row for row in session.calls[-1].reply_markup.inline_keyboard)
    await app.bot.session.close()


async def test_old_catalog_purchase_callback_opens_existing_subscription():
    app, commerce, session = setup()
    await app.execute("101", "9223372036854775700", "products", {"intent": "purchase"}, None, "")
    assert "Мой &lt;VPN&gt;" in session.calls[-1].text
    assert not any(call[0] in {"quote", "create"} for call in commerce.calls)
    assert not commerce.orders
    await app.bot.session.close()


async def test_customer_without_subscription_can_still_start_first_purchase():
    app, commerce, session = setup()
    commerce.subscriptions = []
    await app.execute("101", "9223372036854775700", "subscriptions", {}, None, "")
    assert any(
        "Добавить подписку" in button.text
        for row in session.calls[-1].reply_markup.inline_keyboard
        for button in row
    )
    await app.bot.session.close()
