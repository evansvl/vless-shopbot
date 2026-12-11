"""Stored operations records on the real `/operations` routes (plan 3.5, row 2.4).

The web app, the SQLite database and the legacy queue are the fixtures of test_operations_web.py.
"""

import test_operations_web as web
import test_shipap_operational_monitor as base
from sqlalchemy import select
from test_shipap_background_jobs import ACCOUNT
from test_web import app, login, token  # noqa: F401  (the Flask app fixture)

from shop_bot.standalone.jobs import record_manual_review
from vless_shopbot_core.money.review import ManualReview
from vless_shopbot_infrastructure.db import Audit, now

jobs, monitor, client = base.jobs, base.monitor, web.client  # the shared fixtures

REVIEW = ManualReview("example-payment", "dp_example_1", "dispute_after_win")


def test_operations_web_page_lists_and_resolves_stored_records(client, monitor):
    """The real `/operations` routes on the SQLite fixture of test_operations_web.py."""
    with monitor.db.transaction() as session:
        review = record_manual_review(session, REVIEW, now())
    login(client)
    page = client.get("/operations").text
    assert review.id in page and "Платёжное событие" in page and "Всего 4" in page
    body = client.get("/operations/api/records?kind=payment_event").json
    assert [item["id"] for item in body["records"]] == [review.id]
    detail = client.get(f"/operations/api/records/payment_event/{review.id}").json
    assert detail["record"]["state"] == "manual_review"
    resolved = client.post(
        f"/operations/api/records/payment_event/{review.id}/resolve",
        json={"token": review.token, "comment": "Проверено у провайдера."},
        headers={"X-CSRFToken": token(client, "/operations")},
    )
    assert resolved.status_code == 200, resolved.json
    assert review.id not in client.get("/operations").text.split("ЖУРНАЛ")[0]
    with monitor.db.transaction() as session:
        [audit] = session.scalars(select(Audit).where(Audit.target == review.id)).all()
        assert (audit.action, audit.actor_id) == ("payment_event_reviewed", ACCOUNT)
