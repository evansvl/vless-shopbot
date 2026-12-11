"""The `/support` pages of the web admin on standalone Postgres (row 3.6a, spec 8.7).

The inbox is the real `SupportInbox` over a fresh database; only the configured runtime of the
web panel is a stand-in.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest
from test_web import app, login, token  # noqa: F401  (the Flask app fixture)

from shop_bot.standalone import StandaloneContext, outbox, support
from shop_bot.standalone.support import SupportInbox
from shop_bot.web.routes import support as routes
from vless_shopbot_infrastructure.db import Database, Setting

from .harness import ManualClock
from .test_outbox_delivery import TOKEN
from .test_support_desk import SCOPE, customer, outbox_rows

ACTOR = 4567


@pytest.fixture
def panel(app, standalone_database, monkeypatch):  # noqa: F811
    db = Database(standalone_database)
    env = {"TELEGRAM_BOT_TOKEN": TOKEN}
    ctx = StandaloneContext(db=db, scope=SCOPE, clock=ManualClock(), env=env)
    runtime = SimpleNamespace(web=SimpleNamespace(actor=lambda: ACTOR))
    monkeypatch.setattr(routes, "_configured_runtime", lambda: runtime)
    monkeypatch.setattr(routes, "inbox_for", lambda _: SupportInbox(ctx))
    app.context_processor(lambda: {"customer_runtime": True})
    client = app.test_client()
    yield client, ctx, support.make(ctx)
    db.engine.dispose()


async def test_pages_need_a_login(panel):
    client, _, _ = panel
    for path in ("/support", "/support/00000000-0000-4000-8000-000000000001"):
        response = client.get(path)
        assert response.status_code == 302 and response.location.endswith("/login")


async def test_list_thread_answer_and_close(panel):
    client, ctx, desk = panel
    c = customer(ctx)
    ticket = await desk.open_or_append(SCOPE, c, "Не подключается <телефон>", None, "k1")
    await desk.open_or_append(SCOPE, c, None, "example-photo", "k2")
    login(client)
    page = client.get("/support").text
    assert "Обращение #1" in page and "@example_user" in page and "Ждёт ответа (1)" in page
    assert "Фото или файл" in page  # the latest message is the photo
    assert '<a class="sidebar-link active" href="/support" aria-current="page">' in page
    assert "—" not in page
    thread = client.get(f"/support/{ticket.id}").text
    assert "Не подключается &lt;телефон&gt;" in thread and "Скачать вложение" in thread
    response = client.post(
        f"/support/{ticket.id}/reply",
        data={"csrf_token": token(client, f"/support/{ticket.id}"), "body": "Обновите подписку."},
    )
    assert response.status_code == 302
    after = client.get(response.location).text
    assert "Ответ отправлен в бот." in after and "Отправляется" in after
    assert "Обновите подписку." in after
    [answer] = outbox_rows(ctx, "customer")
    assert answer.payload["text"].endswith("Ответ по обращению #1:\n\nОбновите подписку.")
    assert "Есть ответ (1)" in client.get("/support?status=answered").text
    client.post(
        f"/support/{ticket.id}/close",
        data={"csrf_token": token(client, f"/support/{ticket.id}")},
    )
    closed = client.get(f"/support/{ticket.id}").text
    assert "Обращение закрыто, пользователь получит уведомление." in closed
    assert "Ответить в закрытое обращение нельзя." in closed and 'name="body"' not in closed
    assert "Обращений нет" in client.get("/support").text  # the default filter is «Ждёт ответа»
    assert "Обращение #1" in client.get("/support?status=all").text


async def test_refusals_are_shown(panel):
    client, ctx, desk = panel
    c = customer(ctx)
    ticket = await desk.open_or_append(SCOPE, c, "Вопрос", None, "k1")
    login(client)
    with ctx.db.transaction() as session:
        session.add(Setting(key=outbox.PAUSE_KEY, value={"token": "x"}))
    response = client.post(
        f"/support/{ticket.id}/reply",
        data={"csrf_token": token(client, f"/support/{ticket.id}"), "body": "Ответ"},
    )
    page = client.get(response.location).text
    assert "токен бота не указан или Telegram его" in page
    assert outbox_rows(ctx, "customer") == []
    missing = client.get("/support/00000000-0000-4000-8000-000000000001", follow_redirects=True)
    assert "Обращение не найдено." in missing.text
    without_csrf = client.post(f"/support/{ticket.id}/close", data={})
    assert without_csrf.status_code == 400
    assert re.search(r"Ждёт ответа \(1\)", client.get("/support").text)
