"""Editable customer-facing Telegram copy."""

from flask import flash, redirect, render_template, request, url_for

from shop_bot.db.settings import get_setting
from shop_bot.services.settings import public_settings, save_settings
from shop_bot.web.security import login_required


def register(app, controller):
    @app.route("/messages", methods=["GET", "POST"])
    @login_required
    def messages_page():
        if request.method == "POST":
            save_settings(request.form)
            flash("Тексты сохранены. Новые сообщения будут использоваться сразу.", "success")
            return redirect(url_for("messages_page"))
        return render_template(
            "messages.html",
            settings=public_settings(),
            bot_status=controller.get_status(),
            all_settings_ok=all(
                get_setting(key)
                for key in ("telegram_bot_token", "telegram_bot_username", "admin_telegram_id")
            ),
        )
