"""The `/operations` page and its JSON API in the web admin (plan 3.5).

The queue is the real `StandaloneOperationsQueue` on the SQLite fixture of
test_shipap_operational_monitor.py; only the configured runtime is a stand-in.
"""

import re
from datetime import timedelta
from types import SimpleNamespace

import pytest
import test_shipap_operational_monitor as base
from sqlalchemy import select
from test_operations_queue import add_job, add_order, queue
from test_shipap_background_jobs import ACCOUNT
from test_web import app, login, token  # noqa: F401  (the Flask app fixture)

from shop_bot.web.routes import operations as routes
from vless_shopbot_infrastructure.db import Audit, Job, Setting

jobs, monitor = base.jobs, base.monitor  # the shared SQLite fixtures


@pytest.fixture
def client(app, monitor, monkeypatch):  # noqa: F811
    service = queue(monitor)
    runtime = SimpleNamespace(admin=service.admin, web=SimpleNamespace(actor=lambda: ACCOUNT))
    monkeypatch.setattr(routes, "_configured_runtime", lambda: runtime)
    add_job(monitor.db, "job-review", timedelta(minutes=5))
    add_job(monitor.db, "job-failed", timedelta(hours=2), state="failed")
    add_order(monitor.db, "order-reconcile", timedelta(minutes=30))
    return app.test_client()


def audits(monitor):
    with monitor.db.transaction() as session:
        return [(a.action, a.target, a.actor_id, a.reason) for a in session.scalars(select(Audit))]


def listed(page):
    """The queue part of the page, without the styles and the journal."""
    return page.split("ТРЕБУЮТ ВНИМАНИЯ")[1].split("ЖУРНАЛ")[0]


def record_token(page, identifier):
    match = re.search(
        r'action="/operations/\w+/' + identifier + r'/resolve">.*?name="token" value="([0-9a-f]+)"',
        page,
        re.S,
    )
    return match[1]


def test_page_and_api_need_a_login(client):
    response = client.get("/operations")
    assert response.status_code == 302 and response.location.endswith("/login")
    response = client.get("/operations/api/records")
    assert response.status_code == 401 and response.json["code"] == "login_required"
    response = client.post("/operations/api/records/job/job-review/resolve", json={"token": "x"})
    assert response.status_code == 400 and response.json["code"] == "csrf_failed"


def test_page_lists_records_with_details_and_filters(client):
    client.application.context_processor(lambda: {"customer_runtime": True})
    login(client)
    page = client.get("/operations").text
    assert "Очередь операций" in page and "Всего 3" in page
    queue_part = listed(page)
    assert (
        queue_part.index("job-review")
        < queue_part.index("order-reconcile")
        < queue_part.index("job-failed")
    )
    assert "Фоновая задача" in page and "на проверке" in page and "5 мин" in page
    assert "<details" in page and "panel_unavailable" in page and "Код состояния" in page
    # The whole row is the toggle, with a visible label.
    assert '<span class="op-more">Подробнее</span>' in page
    assert page.count(">Решено</button>") == 3 and 'name="comment"' in page
    assert '<a class="sidebar-link active" href="/operations" aria-current="page">' in page
    assert "—" not in page
    failed = client.get("/operations?kind=job&state=failed").text
    assert "job-failed" in listed(failed)
    assert "job-review" not in listed(failed) and "order-reconcile" not in listed(failed)
    assert '<option value="job" selected>Фоновая задача (1)</option>' in failed
    orders = client.get("/operations?kind=order").text
    assert "order-reconcile" in listed(orders) and "job-" not in listed(orders)
    since = client.get("/operations?since=2000-01-01T00:00:00Z").text
    assert "Только записи, которые появились с 2000-01-01T00:00:00Z." in since
    broken = client.get("/operations?kind=invoice")
    assert broken.status_code == 200 and "Неизвестный вид записи: invoice." in broken.text
    assert "job-review" in listed(broken.text)  # the unfiltered queue instead


def test_resolve_with_a_comment_keeps_the_filter_and_writes_the_journal(client, monitor):
    login(client)
    page = client.get("/operations?kind=job").text
    response = client.post(
        "/operations/job/job-review/resolve",
        data={
            "csrf_token": token(client, "/operations"),
            "token": record_token(page, "job-review"),
            "comment": "Панель снова доступна.",
            "back": "kind=job&cursor=abc&evil=1",
        },
    )
    assert response.status_code == 302 and response.location == "/operations?kind=job"
    after = client.get(response.location).text
    assert "Запись job-re отмечена решённой." in after
    assert "job-review" not in listed(after) and "job-failed" in listed(after)
    journal = after.split("ЖУРНАЛ")[1]
    assert "Закрыл: Telegram 4567" in journal and "Панель снова доступна." in journal
    # The journal links to the closed record, which keeps who and when closed it.
    assert 'href="/operations/job/job-review"' in journal
    record = client.get("/operations/job/job-review").text
    assert "ЗАКРЫТА" in record and "Закрыл: Telegram 4567" in record
    assert "Панель снова доступна." in record and ">Решено</button>" not in record
    assert audits(monitor) == [("job_reviewed", "job-review", ACCOUNT, "Панель снова доступна.")]


def test_stale_record_is_reported_and_nothing_is_written(client, monitor):
    login(client)
    page = client.get("/operations").text
    assert 'href="/operations"' not in page  # the nav link needs the customer runtime
    stale = record_token(page, "job-review")
    with monitor.db.transaction() as session:
        session.get(Job, "job-review").attempts += 1
    response = client.post(
        "/operations/job/job-review/resolve",
        data={"csrf_token": token(client, "/operations"), "token": stale, "comment": ""},
        follow_redirects=True,
    )
    assert "Запись изменилась. Обновите очередь и проверьте её заново." in response.text
    assert audits(monitor) == []
    with monitor.db.transaction() as session:
        assert session.get(Setting, "job-review:job-review") is None
    missing_csrf = client.post("/operations/job/job-review/resolve", data={"token": stale})
    assert missing_csrf.status_code == 400


def test_json_api(client, monitor):
    login(client)
    listed = client.get("/operations/api/records?kind=job&limit=1")
    assert listed.status_code == 200
    body = listed.json
    assert [item["id"] for item in body["records"]] == ["job-review"]
    assert body["counts"]["order"] == 1 and body["total"] == 3 and body["next_cursor"]
    following = client.get("/operations/api/records?kind=job&limit=1&cursor=" + body["next_cursor"])
    assert [item["id"] for item in following.json["records"]] == ["job-failed"]
    assert following.json["next_cursor"] is None
    detail = client.get("/operations/api/records/order/order-reconcile").json
    assert detail["record"]["state_label"] == "нужна сверка" and detail["journal"] == []
    assert client.get("/operations/api/records/order/missing").status_code == 404
    bad = client.get("/operations/api/records?state=lost")
    assert bad.status_code == 400 and bad.json["code"] == "operations_filter_invalid"

    csrf = token(client, "/operations")
    path = "/operations/api/records/order/order-reconcile/resolve"
    no_csrf = client.post(path, json={"token": detail["record"]["token"]})
    assert no_csrf.status_code == 400 and no_csrf.json["code"] == "csrf_failed"
    stale = client.post(path, json={"token": "0" * 64}, headers={"X-CSRFToken": csrf})
    assert stale.status_code == 409 and stale.json["code"] == "operation_review_stale"
    too_long = client.post(
        path,
        json={"token": detail["record"]["token"], "comment": "я" * 501},
        headers={"X-CSRFToken": csrf},
    )
    assert too_long.status_code == 400 and audits(monitor) == []
    resolved = client.post(
        path,
        json={"token": detail["record"]["token"], "comment": "Сверено вручную."},
        headers={"X-CSRFToken": csrf},
    )
    assert resolved.status_code == 200
    entry = resolved.json["resolution"]
    assert (entry["kind"], entry["id"], entry["actor"], entry["comment"]) == (
        "order",
        "order-reconcile",
        str(ACCOUNT),
        "Сверено вручную.",
    )
    closed = client.get("/operations/api/records/order/order-reconcile")
    assert closed.status_code == 200
    assert closed.json["record"]["resolved"] is True
    assert closed.json["record"]["can_resolve"] is False
    assert closed.json["journal"] == [entry]
    assert client.get("/operations/api/records").json["recent"][0]["id"] == "order-reconcile"


def test_record_page(client):
    login(client)
    page = client.get("/operations/order/order-reconcile").text
    assert "Заказ order-" in page and "нужна сверка" in page and ">Решено</button>" in page
    assert "Эту запись ещё никто не закрывал." in page
    missing = client.get("/operations/job/missing", follow_redirects=True)
    assert "Запись не найдена или уже не требует внимания." in missing.text
