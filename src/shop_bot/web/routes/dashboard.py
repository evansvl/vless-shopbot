from math import ceil

from flask import flash, redirect, render_template, request, url_for

from shop_bot.db.admin import find_users
from shop_bot.db.repositories import (
    ban_user,
    get_all_users,
    get_daily_stats_for_charts,
    get_paginated_transactions,
    get_total_spent_sum,
    get_user_count,
    unban_user,
)
from shop_bot.db.settings import get_setting
from shop_bot.db.subscriptions import get_total_keys_count, get_user_keys
from shop_bot.web.security import login_required


def register(app, controller):
    def get_common_template_data():
        bot_status = controller.get_status()
        required_for_start = ["telegram_bot_token", "telegram_bot_username", "admin_telegram_id"]
        all_settings_ok = all(get_setting(key) for key in required_for_start)
        return {"bot_status": bot_status, "all_settings_ok": all_settings_ok}

    @app.route("/")
    @login_required
    def index():
        return redirect(url_for("admin_page"))

    @app.route("/dashboard")
    @login_required
    def dashboard_page():
        stats = {
            "user_count": get_user_count(),
            "total_keys": get_total_keys_count(),
            "total_spent": get_total_spent_sum(),
            "backend_count": int(bool(get_setting("remnawave_base_url"))),
        }

        page = max(1, request.args.get("page", 1, type=int))
        per_page = 8

        transactions, total_transactions = get_paginated_transactions(page=page, per_page=per_page)
        total_pages = ceil(total_transactions / per_page)

        chart_data = get_daily_stats_for_charts(days=30)
        common_data = get_common_template_data()

        return render_template(
            "dashboard.html",
            stats=stats,
            chart_data=chart_data,
            transactions=transactions,
            current_page=page,
            total_pages=total_pages,
            **common_data,
        )

    @app.route("/users")
    @login_required
    def users_page():
        query = request.args.get("q", "").strip()
        users = find_users(query) if query else get_all_users()
        for user in users:
            user["user_keys"] = get_user_keys(user["telegram_id"])

        common_data = get_common_template_data()
        return render_template("users.html", users=users, query=query, **common_data)

    @app.route("/start-shop-bot", methods=["POST"])
    @login_required
    def start_shop_bot_route():
        result = controller.start_shop_bot()
        flash(
            result.get("message", "An error occurred."),
            "success" if result.get("status") == "success" else "danger",
        )
        return redirect(url_for("dashboard_page"))

    @app.route("/stop-shop-bot", methods=["POST"])
    @login_required
    def stop_shop_bot_route():
        result = controller.stop_shop_bot()
        flash(
            result.get("message", "An error occurred."),
            "success" if result.get("status") == "success" else "danger",
        )
        return redirect(url_for("dashboard_page"))

    @app.route("/start-support-bot", methods=["POST"])
    @login_required
    def start_support_bot_route():
        result = controller.start_support_bot()
        flash(
            result.get("message", "An error occurred."),
            "success" if result.get("status") == "success" else "danger",
        )
        return redirect(url_for("dashboard_page"))

    @app.route("/stop-support-bot", methods=["POST"])
    @login_required
    def stop_support_bot_route():
        result = controller.stop_support_bot()
        flash(
            result.get("message", "An error occurred."),
            "success" if result.get("status") == "success" else "danger",
        )
        return redirect(url_for("dashboard_page"))

    @app.route("/users/ban/<int:user_id>", methods=["POST"])
    @login_required
    def ban_user_route(user_id):
        ban_user(user_id)
        flash(f"Пользователь {user_id} был заблокирован.", "success")
        return redirect(url_for("users_page"))

    @app.route("/users/unban/<int:user_id>", methods=["POST"])
    @login_required
    def unban_user_route(user_id):
        unban_user(user_id)
        flash(f"Пользователь {user_id} был разблокирован.", "success")
        return redirect(url_for("users_page"))
