"""Mobile Telegram cabinet backed by the same account, commerce and payment services as the bot."""

import hmac
import logging
from functools import wraps
from io import BytesIO
from urllib.parse import urlsplit
from uuid import uuid4

import qrcode
from flask import abort, g, jsonify, make_response, render_template, request
from sqlalchemy import func, select

from shop_bot.core.exceptions import ServiceError
from shop_bot.db.settings import get_setting
from shop_bot.port.context import current
from shop_bot.port.models import Checkout
from vless_shopbot_core.errors import DomainError
from vless_shopbot_infrastructure.db import Order, Payment, Quote
from vless_shopbot_infrastructure.legal import render_legal_html
from vless_shopbot_infrastructure.telegram_auth import TelegramAuth

log = logging.getLogger(__name__)
COOKIE_NAME = "cabinet_session"
COOKIE_TTL = 8 * 60 * 60
FLOW_COOKIE_NAME = "cabinet_login_flow"
FLOW_TTL = 10 * 60
MINIAPP_PATH = "/cabinet"
TELEGRAM_WEB_ORIGINS = (
    "https://web.telegram.org",
    "https://webk.telegram.org",
    "https://webz.telegram.org",
)
MINIAPP_FRAME_POLICY = "frame-ancestors " + " ".join(TELEGRAM_WEB_ORIGINS)


def _cookie_options(secure):
    # Inside the Telegram Web iframe the cabinet is a third-party context: Lax cookies are
    # neither stored nor sent there. A partitioned cookie works in the frame and top level alike.
    if secure:
        return {
            "secure": True,
            "samesite": "None",
            "partitioned": True,
            "httponly": True,
            "path": MINIAPP_PATH,
        }
    return {"secure": False, "samesite": "Lax", "httponly": True, "path": MINIAPP_PATH}


def _delete_legacy_cookie(response, name):
    # Cookies issued before partitioned cookies are a separate, unpartitioned cookie with the same
    # name. The browser would send it first and hide the new one, so it is removed on every write.
    response.delete_cookie(name, **_cookie_options(False) | {"secure": True})


def _set_cookie(response, runtime, name, value, max_age):
    secure = runtime.settings.cookie_secure
    if secure:
        _delete_legacy_cookie(response, name)
    response.set_cookie(name, value, max_age=max_age, **_cookie_options(secure))


def _delete_cookie(response, runtime, name):
    secure = runtime.settings.cookie_secure
    response.delete_cookie(name, **_cookie_options(secure))
    if secure:
        _delete_legacy_cookie(response, name)


def _runtime():
    runtime = current()
    if not runtime or not runtime.commerce or not runtime.accounts or not runtime.redis:
        raise DomainError(
            "cabinet_unavailable", "Кабинет временно недоступен. Попробуйте позже.", 503
        )
    return runtime


def _error(error, default_status=400):
    if isinstance(error, DomainError):
        return jsonify(error=error.message, code=error.code), error.status
    if isinstance(error, ServiceError):
        return jsonify(error=str(error)), default_status
    return jsonify(error="Не удалось выполнить запрос. Попробуйте позже."), 503


def _api(handler):
    @wraps(handler)
    def wrapped(*args, **kwargs):
        try:
            return handler(*args, **kwargs)
        except (DomainError, ServiceError) as error:
            return _error(error)
        except (ValueError, TypeError, KeyError):
            return jsonify(error="Проверьте введённые данные."), 400
        except Exception as error:  # Keep internals and provider data out of the public response.
            log.error("operation=cabinet_api error_type=%s", type(error).__name__)
            return _error(error, 503)

    return wrapped


def _authenticated(handler):
    @_api
    @wraps(handler)
    def wrapped(*args, **kwargs):
        runtime = _runtime()
        token = request.cookies.get(COOKIE_NAME, "")
        account, auth_session = runtime.accounts.session(token)
        if request.method != "GET":
            supplied = request.headers.get("X-Cabinet-CSRF", "")
            if not supplied or not hmac.compare_digest(supplied, auth_session.csrf):
                return jsonify(error="Обновите кабинет и повторите действие."), 403
        g.cabinet_runtime = runtime
        g.cabinet_account = account
        g.cabinet_auth_session = auth_session
        return handler(*args, **kwargs)

    return wrapped


def _catalog_data(catalog):
    products = []
    for product in catalog.get("products", []):
        products.append(
            {
                "id": product["id"],
                "name": product["name"],
                "description": product.get("description") or "",
                "price": product.get("price"),
                "currency": product.get("currency", "RUB"),
                "tier_level": product.get("tier_level", 0),
                "included_devices": product.get("included_devices"),
                "periods": product.get("periods") or catalog.get("periods", []),
                "base_period_days": product.get("base_period_days"),
                "highlighted": product.get("highlighted", False),
            }
        )
    methods = [
        {
            "id": method.get("id"),
            "label": method.get("label") or method.get("id"),
            "available": method.get("available") is True,
            "unavailable_reason": method.get("unavailable_reason"),
        }
        for method in catalog.get("payment_methods", [])
    ]
    return products, methods


def _safe_https(value):
    if (
        not isinstance(value, str)
        or not value
        or any(ord(char) <= 32 or ord(char) == 127 for char in value)
    ):
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme == "https" and parts.hostname and not parts.username and not parts.password:
            return value
    except ValueError:
        pass
    return None


def _order_history(runtime, account_id):
    with runtime.db.transaction() as session:
        rows = session.execute(
            select(
                Order,
                Quote,
                Checkout,
                select(func.max(Payment.paid_at))
                .where(Payment.order_id == Order.id)
                .scalar_subquery(),
            )
            .join(Quote, Quote.id == Order.quote_id)
            .outerjoin(Checkout, Checkout.id == Order.id)
            .where(Order.account_id == account_id)
            .order_by(Order.created_at.desc())
            .limit(30)
        ).all()
        return [
            {
                "id": order.id,
                "name": quote.snapshot.get("product_name") or "Подписка",
                "amount": str(order.amount),
                "currency": order.currency,
                "status": order.status,
                "provider": checkout.provider
                if checkout
                else (quote.snapshot.get("payment_method") or {}).get("id"),
                "checkout_state": checkout.state if checkout else None,
                "checkout_url": _safe_https(checkout.url) if checkout else None,
                "created_at": order.created_at.isoformat() if order.created_at else None,
                "paid_at": paid_at.isoformat() if paid_at else None,
            }
            for order, quote, checkout, paid_at in rows
        ]


def _payload(runtime, account):
    account_id = account.id
    dashboard = runtime.commerce.dashboard(account_id)
    catalog = runtime.commerce.catalog()
    products, methods = _catalog_data(catalog)
    return {
        "account": dashboard["account"],
        "subscriptions": dashboard["subscriptions"],
        "deletion_notices": dashboard.get("subscription_deletion_notices", []),
        "bonus_balance": dashboard["bonus_balance"],
        "bonus_reserved": dashboard.get("bonus_reserved", "0.00"),
        "credit_available": dashboard.get("credit_available", "0.00"),
        "credit_currency": dashboard.get("credit_currency"),
        "active_promo": dashboard.get("active_promo"),
        "referral": dashboard.get("referral") or runtime.commerce.referral_info(account_id),
        "promo_claim_targets": runtime.commerce.promo_claim_targets(account_id),
        "products": products,
        "payment_methods": methods,
        "orders": _order_history(runtime, account_id),
        "trial_enabled": bool(catalog.get("trial_enabled")),
        "support_url": _safe_https(runtime.settings.support_url or get_setting("support_user")),
        "instructions": {
            key: _safe_https(get_setting(key))
            for key in ("android_url", "ios_url", "windows_url", "linux_url")
        },
        "app_name": runtime.settings.app_name,
    }


def _valid_target(runtime, account_id, subscription_id):
    dashboard = runtime.commerce.dashboard(account_id)
    return next(
        (item for item in dashboard["subscriptions"] if item["id"] == subscription_id), None
    )


def register(app, csrf):
    # The session-bound form token lives in the Lax Flask session cookie, which the Telegram Web
    # iframe does not send. Cabinet API writes are JSON only: a cross-site page cannot send such a
    # request without a CORS preflight, which this app never grants. Signed-in writes are also
    # checked against X-Cabinet-CSRF.
    @app.before_request
    def cabinet_api_json_only():
        if request.path.startswith("/cabinet/api/") and request.method not in {
            "GET",
            "HEAD",
            "OPTIONS",
        }:
            if not request.is_json:
                return jsonify(error="Обновите кабинет и повторите действие."), 415
        return None

    @app.get("/cabinet")
    def cabinet_page():
        username = (get_setting("telegram_bot_username") or "").lstrip("@")
        return render_template(
            "cabinet.html",
            bot_url="https://t.me/" + username if username else None,
        )

    @app.get("/legal/<document_type>")
    def legal_document_page(document_type):
        if document_type not in {"offer", "privacy"}:
            abort(404)
        runtime = _runtime()
        state, document, nodes = runtime.commerce.legal.document(document_type)
        if not document:
            abort(404)
        title = (
            "Пользовательское соглашение"
            if document_type == "offer"
            else "Политика конфиденциальности"
        )
        return render_template(
            "legal_document.html",
            title=title,
            document=document,
            draft=state.get("draft", False),
            content_html=render_legal_html(nodes),
        )

    @app.post("/cabinet/api/auth")
    @_api
    def cabinet_auth():
        body = request.get_json(silent=True)
        init_data = body.get("init_data") if isinstance(body, dict) else None
        if not isinstance(init_data, str) or not init_data:
            return jsonify(error="Откройте кабинет через кнопку в Telegram."), 400
        runtime = _runtime()
        auth = TelegramAuth(runtime.accounts)
        token, result = auth.miniapp(
            init_data,
            request.remote_addr or "0.0.0.0",
            legal_accepted=body.get("legal_accepted") is True,
            documents=body.get("documents"),
            browser_label="Telegram Mini App",
        )
        response = make_response(
            jsonify(account=result["account"], csrf_token=result["csrf_token"])
        )
        _set_cookie(response, runtime, COOKIE_NAME, token, COOKIE_TTL)
        return response

    @app.get("/cabinet/api/session")
    @_authenticated
    def cabinet_session():
        return jsonify(
            account={
                "id": str(g.cabinet_account.id),
                "telegram_id": str(g.cabinet_account.telegram_id or ""),
                "username": g.cabinet_account.telegram_username,
            },
            csrf_token=g.cabinet_auth_session.csrf,
        )

    @app.get("/cabinet/api/login-options")
    @_api
    def cabinet_login_options():
        runtime = _runtime()
        auth = TelegramAuth(runtime.accounts)
        return jsonify(
            telegram_deep_link_enabled=auth.deep_link_enabled,
            bot_username=runtime.settings.telegram_bot_username if auth.deep_link_enabled else None,
            legal=runtime.commerce.legal.public(),
        )

    @app.post("/cabinet/api/auth/deep-link")
    @_api
    def cabinet_auth_deep_link():
        runtime = _runtime()
        flow = TelegramAuth(runtime.accounts).begin_deep_link(request.remote_addr or "0.0.0.0")
        response = make_response(
            jsonify(
                token=flow["token"],
                url=flow["url"],
                code=flow["code"],
                expires_at=flow["expires_at"],
            )
        )
        _set_cookie(response, runtime, FLOW_COOKIE_NAME, flow["browser"], FLOW_TTL)
        return response

    @app.get("/cabinet/api/auth/deep-link/<token>")
    @_api
    def cabinet_auth_deep_link_status(token):
        runtime = _runtime()
        return jsonify(
            TelegramAuth(runtime.accounts).deep_link_status(
                token, request.cookies.get(FLOW_COOKIE_NAME, "")
            )
        )

    @app.post("/cabinet/api/auth/deep-link/complete")
    @_api
    def cabinet_auth_deep_link_complete():
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify(error="Не удалось прочитать подтверждение Telegram."), 400
        runtime = _runtime()
        token, result = TelegramAuth(runtime.accounts).complete_deep_link(
            body.get("token"),
            request.cookies.get(FLOW_COOKIE_NAME, ""),
            request.remote_addr or "0.0.0.0",
            legal_accepted=body.get("legal_accepted") is True,
            documents=body.get("documents"),
            browser_label="Telegram Web",
        )
        response = make_response(
            jsonify(account=result["account"], csrf_token=result["csrf_token"])
        )
        _set_cookie(response, runtime, COOKIE_NAME, token, COOKIE_TTL)
        _delete_cookie(response, runtime, FLOW_COOKIE_NAME)
        return response

    @app.get("/cabinet/api/data")
    @_authenticated
    def cabinet_data():
        return jsonify(_payload(g.cabinet_runtime, g.cabinet_account))

    @app.post("/cabinet/api/logout")
    @_authenticated
    def cabinet_logout():
        runtime = g.cabinet_runtime
        runtime.accounts.logout(g.cabinet_auth_session.id)
        response = make_response(jsonify(ok=True))
        _delete_cookie(response, runtime, COOKIE_NAME)
        return response

    @app.post("/cabinet/api/quote")
    @_authenticated
    def cabinet_quote():
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify(error="Не удалось прочитать расчёт."), 400
        runtime, account_id = g.cabinet_runtime, g.cabinet_account.id
        product_id = body.get("product_id")
        period_days = body.get("period_days")
        action = body.get("action")
        subscription_id = body.get("subscription_id") or None
        payment_method = body.get("payment_method") or None
        if not isinstance(product_id, str) or not 1 <= len(product_id) <= 64:
            return jsonify(error="Выберите тариф."), 400
        if type(period_days) is not int or not 1 <= period_days <= 730:
            return jsonify(error="Выберите срок подписки."), 400
        if action not in {"purchase", "renew", "upgrade", "downgrade"}:
            return jsonify(error="Недопустимое действие с подпиской."), 400
        catalog = runtime.commerce.catalog()
        available = {
            item["id"]
            for item in catalog.get("payment_methods", [])
            if item.get("available") is True
        }
        if payment_method not in available:
            return jsonify(error="Способ оплаты сейчас недоступен."), 409
        arguments = dict(
            product_id=product_id,
            period_days=period_days,
            action=action,
            subscription_id=subscription_id,
            promo_code=(body.get("promo_code") or None),
            payment_method=payment_method,
        )
        if body.get("use_bonus") is True:
            quote = runtime.commerce.quote_with_max_bonus(account_id, **arguments)
        else:
            quote = runtime.commerce.quote(account_id, **arguments)
        return jsonify(quote)

    @app.post("/cabinet/api/order")
    @_authenticated
    def cabinet_order():
        body = request.get_json(silent=True)
        quote_id = body.get("quote_id") if isinstance(body, dict) else None
        if not isinstance(quote_id, str) or not 1 <= len(quote_id) <= 64:
            return jsonify(error="Сначала рассчитайте стоимость."), 400
        runtime, account_id = g.cabinet_runtime, g.cabinet_account.id
        order = runtime.commerce.create_order(
            account_id, quote_id, "cabinet:" + uuid4().hex, source="cabinet"
        )
        with runtime.db.transaction() as session:
            checkout = session.get(Checkout, order["id"])
            if checkout and checkout.url:
                order["checkout_url"] = checkout.url
                order["checkout_state"] = checkout.state
                order["provider"] = checkout.provider
        return jsonify(order)

    @app.post("/cabinet/api/promo")
    @_authenticated
    def cabinet_promo():
        body = request.get_json(silent=True)
        code = body.get("code") if isinstance(body, dict) else None
        if not isinstance(code, str) or not 1 <= len(code.strip()) <= 40:
            return jsonify(error="Введите промокод."), 400
        result = g.cabinet_runtime.commerce.activate_promo(g.cabinet_account.id, code.strip())
        return jsonify(result)

    @app.post("/cabinet/api/promo/claim")
    @_authenticated
    def cabinet_promo_claim():
        body = request.get_json(silent=True)
        code = body.get("code") if isinstance(body, dict) else None
        sid = body.get("subscription_id") if isinstance(body, dict) else None
        if not isinstance(code, str):
            return jsonify(error="Промокод не найден."), 400
        result = g.cabinet_runtime.commerce.claim_promo(g.cabinet_account.id, code, sid)
        return jsonify(result)

    @app.post("/cabinet/api/trial")
    @_authenticated
    def cabinet_trial():
        return jsonify(g.cabinet_runtime.commerce.trial(g.cabinet_account.id))

    @app.get("/cabinet/api/subscriptions/<subscription_id>/qr")
    @_authenticated
    def cabinet_qr(subscription_id):
        sub = _valid_target(g.cabinet_runtime, g.cabinet_account.id, subscription_id)
        if not sub or not sub.get("connection_url"):
            return jsonify(error="Ссылка подключения пока недоступна."), 404
        image = qrcode.make(sub["connection_url"])
        output = BytesIO()
        image.save(output, format="PNG")
        response = make_response(output.getvalue())
        response.mimetype = "image/png"
        return response

    @app.get("/cabinet/api/subscriptions/<subscription_id>/devices")
    @_authenticated
    def cabinet_devices(subscription_id):
        runtime, account_id = g.cabinet_runtime, g.cabinet_account.id
        sub = _valid_target(runtime, account_id, subscription_id)
        if not sub:
            return jsonify(error="Подписка не найдена."), 404
        return jsonify(runtime.customer.inventory(account_id, subscription_id, refresh=True))

    @app.post("/cabinet/api/subscriptions/<subscription_id>/devices/revoke")
    @_authenticated
    def cabinet_revoke_device(subscription_id):
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or body.get("confirmed") is not True:
            return jsonify(error="Подтвердите отключение устройства."), 400
        device_id = body.get("device_id")
        generation = body.get("generation")
        if not isinstance(device_id, str) or type(generation) is not int or generation < 1:
            return jsonify(error="Обновите список устройств и повторите действие."), 400
        runtime, account_id = g.cabinet_runtime, g.cabinet_account.id
        sub = _valid_target(runtime, account_id, subscription_id)
        if not sub:
            return jsonify(error="Подписка не найдена."), 404
        result = runtime.customer.revoke_devices(
            account_id,
            subscription_id,
            [device_id],
            "cabinet:" + uuid4().hex,
            confirmed=True,
            expected_generations={device_id: generation},
            operation_mode="single",
        )
        return jsonify(result)

    @app.post("/cabinet/api/subscriptions/<subscription_id>/rotate")
    @_authenticated
    def cabinet_rotate_subscription(subscription_id):
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or body.get("confirmed") is not True:
            return jsonify(error="Подтвердите перевыпуск ссылки."), 400
        runtime, account_id = g.cabinet_runtime, g.cabinet_account.id
        if not _valid_target(runtime, account_id, subscription_id):
            return jsonify(error="Подписка не найдена."), 404
        result = runtime.customer.rotate_credentials(
            account_id,
            subscription_id,
            "cabinet:" + uuid4().hex,
            confirmed=True,
        )
        return jsonify(result)

    for rule in app.url_map.iter_rules():
        if rule.rule.startswith("/cabinet/api/"):
            csrf.exempt(app.view_functions[rule.endpoint])
