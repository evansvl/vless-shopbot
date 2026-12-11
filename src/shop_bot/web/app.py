import logging
from datetime import timedelta

from flask import Flask, flash, jsonify, redirect, request, url_for
from flask_wtf.csrf import CSRFError, CSRFProtect

from shop_bot.core.config import get_settings
from shop_bot.core.exceptions import ServiceError
from shop_bot.core.time import utcnow
from shop_bot.db.session import connect
from shop_bot.integrations.remnawave.exceptions import RemnawaveError
from shop_bot.web import security
from shop_bot.web.routes import (
    admin,
    cabinet,
    commerce_admin,
    dashboard,
    messages,
    operations,
    settings,
    support,
    webhooks,
)

log = logging.getLogger(__name__)


def create_webhook_app(controller):
    config = get_settings()
    config.validate_startup()
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=config.session_secret.get_secret_value(),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=config.cookie_secure,
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        MAX_CONTENT_LENGTH=1024 * 1024,
    )
    csrf = CSRFProtect(app)
    security.register(app)
    admin.register(app, controller)
    dashboard.register(app, controller)
    cabinet.register(app, csrf)
    commerce_admin.register(app, controller)
    messages.register(app, controller)
    operations.register(app, controller)
    settings.register(app, controller)
    support.register(app, controller)
    webhooks.register(app, csrf, controller)

    @app.context_processor
    def current_year():
        from shop_bot.port.context import current

        return {"current_year": utcnow().year, "customer_runtime": bool(current())}

    @app.get("/healthz")
    def health():
        with connect() as conn:
            conn.execute("SELECT 1")
        from shop_bot.port.context import current

        if runtime := current():
            from sqlalchemy import text

            with runtime.db.transaction() as session:
                session.execute(text("SELECT 1"))
        return jsonify(status="ok")

    @app.errorhandler(CSRFError)
    def csrf_error(exc):
        if request.path.startswith("/cabinet/api/"):
            return jsonify(error="Сессия формы устарела. Обновите страницу."), 400
        if request.path.startswith("/operations/api/"):
            return jsonify(
                error="Сессия формы устарела. Обновите страницу.", code="csrf_failed"
            ), 400
        if request.path == "/login":
            flash("Сессия формы входа устарела. Обновите страницу и войдите снова.", "danger")
            return redirect(url_for("login_page"))
        return exc.description, 400

    @app.errorhandler(ServiceError)
    def service_error(exc):
        flash(str(exc), "danger")
        target = "messages_page" if request.path == "/messages" else "settings_page"
        return redirect(url_for(target))

    @app.errorhandler(ValueError)
    def invalid_input(exc):
        flash("Некорректные данные формы. Проверьте значения.", "danger")
        target = "messages_page" if request.path == "/messages" else "settings_page"
        return redirect(url_for(target))

    from vless_shopbot_core.errors import DomainError

    @app.errorhandler(DomainError)
    def customer_error(exc):
        flash(exc.message, "danger")
        target = "messages_page" if request.path == "/messages" else "settings_page"
        return redirect(url_for(target))

    @app.errorhandler(RemnawaveError)
    def remote_error(exc):
        log.warning("operation=admin_remnawave status=%s", exc.status)
        flash("Remnawave временно недоступен. Изменения не завершены.", "danger")
        return redirect(url_for("settings_page"))

    @app.after_request
    def headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        if request.path == cabinet.MINIAPP_PATH:
            # Telegram Web opens the Mini App in an iframe; desktop and mobile clients use a webview.
            response.headers["Content-Security-Policy"] = cabinet.MINIAPP_FRAME_POLICY
        else:
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Cache-Control"] = "no-store"
        return response

    return app
