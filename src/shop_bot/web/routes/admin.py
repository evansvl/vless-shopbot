"""Administration pages using existing panel authentication, CSRF and styling."""

import asyncio
from uuid import uuid4

from flask import flash, redirect, render_template, request, url_for

from shop_bot.core.exceptions import ServiceError
from shop_bot.db import admin as queries
from shop_bot.db.catalog import get_plans
from shop_bot.db.settings import get_setting
from shop_bot.integrations.remnawave.exceptions import RemnawaveError
from shop_bot.services import broadcasts, tariffs
from shop_bot.web.security import login_required


def register(app, controller):
    def common():
        required_for_start = ("telegram_bot_token", "telegram_bot_username", "admin_telegram_id")
        return dict(
            bot_status=controller.get_status(),
            all_settings_ok=all(get_setting(key) for key in required_for_start),
        )

    @app.get("/admin")
    @login_required
    def admin_page():
        return render_template(
            "admin.html", stats=queries.statistics(), referrals=queries.referrals(), **common()
        )

    @app.get("/tariffs")
    @login_required
    def tariffs_page():
        available_squads = []
        try:
            available_squads = asyncio.run(tariffs.squads())
        except (RemnawaveError, ServiceError):
            flash("Список сквадов недоступен. Можно указать UUID вручную.", "warning")
        plans = get_plans(enabled_only=False)
        for plan in plans:
            plan["squads"] = tariffs.get_draft(plan["plan_id"])["internal_squads"]
        return render_template(
            "tariffs.html", plans=plans, available_squads=available_squads, **common()
        )

    @app.get("/broadcasts")
    @login_required
    def broadcasts_page():
        return render_template(
            "broadcasts.html",
            campaigns=broadcasts.list_campaigns(),
            campaign_id=str(uuid4()),
            preview=None,
            **common(),
        )

    @app.post("/broadcasts/preview")
    @login_required
    def preview_broadcast():
        text = request.form.get("text", "").strip()
        if not text or len(text) > 4000:
            raise ServiceError("Введите текст рассылки: от 1 до 4000 символов.")
        return render_template(
            "broadcasts.html",
            campaigns=broadcasts.list_campaigns(),
            campaign_id=request.form.get("campaign_id"),
            preview=text,
            **common(),
        )

    @app.post("/broadcasts/send")
    @login_required
    def send_broadcast():
        broadcasts.queue(request.form.get("campaign_id"), {"text": request.form.get("text", "")})
        flash(
            "Рассылка поставлена в очередь. Результаты обновляются после обработки уведомлений.",
            "success",
        )
        return redirect(url_for("broadcasts_page"))

    @app.context_processor
    def tariff_form_identity():
        return {"tariff_request_key": lambda: str(uuid4())}
