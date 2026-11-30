import hmac
import time
from functools import wraps

from flask import flash, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash

from shop_bot.db.session import connect
from shop_bot.db.settings import get_setting
from shop_bot.services.settings import auth_stamp


def _logged_in():
    if session.get("logged_in") and hmac.compare_digest(
        session.get("auth_stamp", ""), auth_stamp()
    ):
        return True
    session.clear()
    return False


def login_required(handler):
    @wraps(handler)
    def wrapped(*args, **kwargs):
        if not _logged_in():
            return redirect(url_for("login_page"))
        return handler(*args, **kwargs)

    return wrapped


def api_login_required(handler):
    """The same panel session for JSON endpoints: 401 instead of a redirect to the login page."""

    @wraps(handler)
    def wrapped(*args, **kwargs):
        if not _logged_in():
            return jsonify(error="Войдите в панель управления.", code="login_required"), 401
        return handler(*args, **kwargs)

    return wrapped


def register(app):
    def valid_password(value):
        try:
            return check_password_hash(get_setting("panel_password_hash") or "", value)
        except (ValueError, TypeError):
            return False

    @app.route("/login", methods=["GET", "POST"])
    def login_page():
        if request.method == "POST":
            address = request.remote_addr or "unknown"
            with connect(immediate=True) as conn:
                row = conn.execute(
                    "SELECT * FROM login_attempts WHERE address=?", (address,)
                ).fetchone()
                if row and row["failures"] >= 5 and row["until"] > time.time():
                    return render_template("login.html"), 429
                if request.form.get("username") == get_setting("panel_login") and valid_password(
                    request.form.get("password", "")
                ):
                    session.clear()
                    session.update(logged_in=True, auth_stamp=auth_stamp())
                    session.permanent = True
                    conn.execute("DELETE FROM login_attempts WHERE address=?", (address,))
                    return redirect(url_for("admin_page"))
                failures = row["failures"] + 1 if row and row["until"] > time.time() else 1
                conn.execute(
                    "INSERT INTO login_attempts VALUES (?,?,?) ON CONFLICT(address) DO UPDATE SET failures=excluded.failures,until=excluded.until",
                    (address, failures, time.time() + 300),
                )
            flash("Неверный логин или пароль", "danger")
        return render_template("login.html")

    @app.route("/logout", methods=["POST"])
    @login_required
    def logout_page():
        session.clear()
        return redirect(url_for("login_page"))
