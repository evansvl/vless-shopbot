"""Очередь операций в веб-админке: страница `/operations` и её JSON API.

Форму ответа API задаёт ядро (`vless_shopbot_core.operations.to_json`), страница строится из того же
JSON. Кабинет vpn.supply отдаёт тот же формат от своей реализации `OperationsQueue`.
"""

from urllib.parse import parse_qsl

from flask import flash, jsonify, redirect, render_template, request, url_for

from shop_bot.core.exceptions import ServiceError
from shop_bot.standalone.jobs import CombinedOperationsQueue, StoredOperationsQueue
from shop_bot.web.routes.commerce_admin import _common, _configured_runtime
from shop_bot.web.security import api_login_required, login_required
from vless_shopbot_core.errors import DomainError
from vless_shopbot_core.operations import (
    KIND_LABELS,
    STATE_GROUPS,
    OperationFilter,
    Resolution,
    parse_filter,
    short_id,
    to_json,
)
from vless_shopbot_infrastructure.operations_queue import StandaloneOperationsQueue

FILTER_KEYS = ("kind", "state", "since")


def _queue():
    runtime = _configured_runtime()
    actor = runtime.web.actor()
    legacy = StandaloneOperationsQueue(runtime.admin, actor)
    # Records the standalone ports write (manual reviews, failed jobs and messages) join it.
    return CombinedOperationsQueue(legacy, StoredOperationsQueue(legacy.db)), actor


def _filters(values):
    """The filter part of a query: the page keeps it across «Решено», the cursor is dropped."""
    return {key: value for key, value in values if key in FILTER_KEYS and value}


def _text(value):
    return value if isinstance(value, str) else ""


def _api(action):
    try:
        queue, actor = _queue()
        return jsonify(action(queue, actor))
    except DomainError as error:
        return jsonify(to_json(error)), error.status
    except ServiceError as error:
        return jsonify(error=str(error), code="not_configured"), 503


def register(app, controller):
    @app.get("/operations")
    @login_required
    def operations_page():
        queue, _ = _queue()
        try:
            page = queue.list(parse_filter(request.args))
            filters = _filters(request.args.items())
        except DomainError as error:
            flash(error.message, "danger")
            page, filters = queue.list(OperationFilter()), {}
        return render_template(
            "operations/index.html",
            page=to_json(page),
            filters=filters,
            kinds=KIND_LABELS,
            state_groups=[(label, ",".join(states)) for label, states in STATE_GROUPS],
            first_page=not request.args.get("cursor"),
            **_common(controller),
        )

    @app.get("/operations/<kind>/<record_id>")
    @login_required
    def operation_page(kind, record_id):
        queue, _ = _queue()
        detail = queue.get(kind, record_id)
        if detail is None:
            flash("Запись не найдена или уже не требует внимания.", "danger")
            return redirect(url_for("operations_page"))
        return render_template(
            "operations/record.html",
            detail=to_json(detail),
            kinds=KIND_LABELS,
            **_common(controller),
        )

    @app.post("/operations/<kind>/<record_id>/resolve")
    @login_required
    def resolve_operation_route(kind, record_id):
        filters = _filters(parse_qsl(request.form.get("back", "")))
        try:
            queue, actor = _queue()
            queue.resolve(
                Resolution(
                    kind=kind,
                    id=record_id,
                    token=request.form.get("token", ""),
                    actor=actor,
                    comment=request.form.get("comment", ""),
                )
            )
            flash(
                f"Запись {short_id(record_id)} отмечена решённой. "
                "Она вернётся в очередь, если её состояние изменится.",
                "success",
            )
        except (DomainError, ServiceError) as error:
            flash(error.message if isinstance(error, DomainError) else str(error), "danger")
        return redirect(url_for("operations_page", **filters))

    @app.get("/operations/api/records")
    @api_login_required
    def operations_api_records():
        return _api(lambda queue, _: to_json(queue.list(parse_filter(request.args))))

    @app.get("/operations/api/records/<kind>/<record_id>")
    @api_login_required
    def operations_api_record(kind, record_id):
        def read(queue, _):
            detail = queue.get(kind, record_id)
            if detail is None:
                raise DomainError("not_found", "Запись не найдена.", 404)
            return to_json(detail)

        return _api(read)

    @app.post("/operations/api/records/<kind>/<record_id>/resolve")
    @api_login_required
    def operations_api_resolve(kind, record_id):
        payload = request.get_json(silent=True)
        data = payload if isinstance(payload, dict) else request.form

        def resolve(queue, actor):
            resolution = Resolution(
                kind=kind,
                id=record_id,
                token=_text(data.get("token")),
                actor=actor,
                comment=_text(data.get("comment")),
            )
            return to_json(queue.resolve(resolution))

        return _api(resolve)
