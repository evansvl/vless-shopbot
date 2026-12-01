import asyncio
import json
from uuid import uuid4

from flask import flash, redirect, render_template, request, url_for

from shop_bot.db.catalog import delete_plan, get_plans
from shop_bot.db.settings import get_setting
from shop_bot.services import tariffs
from shop_bot.services.payments import payment_diagnostics
from shop_bot.services.settings import public_settings, save_settings
from shop_bot.services.subscriptions import relink_subscription, revoke_user
from shop_bot.web.security import login_required
from vless_shopbot_core.errors import DomainError

RENAME_ACTOR = "веб-панель"


def _rename_service():
    """The panel rename of the running installation; None before the customer runtime starts."""
    from shop_bot.port.context import current
    from shop_bot.standalone.panel import rename_service

    runtime = current()
    if runtime is None or getattr(runtime, "db", None) is None:
        return None
    return rename_service(runtime.db, runtime.instance_id)


def register(app, controller):
    @app.route("/settings", methods=["GET", "POST"])
    @login_required
    def settings_page():
        if request.method == "POST":
            save_settings(request.form)
            flash("Настройки успешно сохранены!", "success")
            return redirect(url_for("settings_page"))
        plans = get_plans(enabled_only=False)
        for plan in plans:
            try:
                squads = json.loads(plan["internal_squads"])
                if not isinstance(squads, list) or not all(isinstance(s, str) for s in squads):
                    raise ValueError
                plan["squads"] = ",".join(squads)
            except (ValueError, TypeError):
                plan["squads"] = plan["internal_squads"] or ""
        return render_template(
            "settings.html",
            settings=public_settings(),
            plans=plans,
            bot_status=controller.get_status(),
            all_settings_ok=all(
                get_setting(key)
                for key in ("telegram_bot_token", "telegram_bot_username", "admin_telegram_id")
            ),
            payment_diagnostics=payment_diagnostics(),
            payment_labels={
                "platega": "Platega",
                "cryptobot": "CryptoBot",
                "telegram_stars": "Telegram Stars",
            },
        )

    @app.get("/panel-rename")
    @login_required
    def panel_rename_page():
        from shop_bot.standalone.panel import LIVE_CHECK, RENAME_ENV, STEP_LABELS
        from shop_bot.web.routes.commerce_admin import _common

        service = _rename_service()
        if service is None:
            flash("Сначала настройте Telegram и Remnawave в разделе настроек.", "warning")
            return redirect(url_for("settings_page"))
        return render_template(
            "panel_rename.html",
            preview=service.preview(),
            live_check=LIVE_CHECK,
            env_name=RENAME_ENV,
            steps=STEP_LABELS,
            **_common(controller),
        )

    @app.post("/panel-rename")
    @login_required
    def panel_rename_start():
        service = _rename_service()
        if service is None:
            return redirect(url_for("settings_page"))
        try:
            queued = service.start(
                request.form.get("plan", ""), request.form.get("confirm") == "yes", RENAME_ACTOR
            )
        except DomainError as error:
            flash(error.message, "danger")
        else:
            flash(
                f"Переименование запущено, в очереди: {queued}. Ошибки появятся в очереди операций.",
                "success",
            )
        return redirect(url_for("panel_rename_page"))

    @app.route("/add-plan", methods=["POST"])
    @login_required
    def add_plan_route():
        data = request.form.to_dict()
        if not data.get("internal_squads", "").strip():
            data["internal_squads"] = ",".join(request.form.getlist("squad_ids"))
        tariffs.save(data, request_key=request.form.get("request_key") or str(uuid4()))
        flash("Тариф сохранён.", "success")
        return redirect(
            url_for(
                "tariffs_page"
                if request.form.get("return_to") == "tariffs_page"
                else "settings_page"
            )
        )

    @app.route("/delete-plan/<plan_id>", methods=["POST"])
    @login_required
    def delete_plan_route(plan_id):
        delete_plan(plan_id)
        flash("Тариф отключён. Существующие подписки сохранятся.", "success")
        return redirect(
            url_for(
                "tariffs_page"
                if request.form.get("return_to") == "tariffs_page"
                else "settings_page"
            )
        )

    @app.route("/users/revoke/<int:user_id>", methods=["POST"])
    @login_required
    def revoke_keys_route(user_id):
        asyncio.run(revoke_user(user_id))
        flash("Отключение доступа пользователя запрошено.", "success")
        return redirect(url_for("users_page"))

    @app.route("/relink-subscription", methods=["POST"])
    @login_required
    def relink_route():
        asyncio.run(
            relink_subscription(int(request.form["key_id"]), int(request.form["remote_id"]))
        )
        flash("Подписка связана с Remnawave.", "success")
        return redirect(url_for("settings_page"))
