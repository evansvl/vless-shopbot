"""Commerce operations for the existing authenticated admin panel."""

import json
from datetime import UTC, datetime

from flask import flash, redirect, render_template, request, url_for

from shop_bot.core.exceptions import ServiceError
from shop_bot.db.settings import get_setting
from shop_bot.port.context import current
from shop_bot.web.security import login_required
from vless_shopbot_core.errors import DomainError
from vless_shopbot_infrastructure.legal import (
    placeholder_legal_configuration,
    validate_legal_contents,
)


def _configured_runtime():
    runtime = current()
    if not runtime or not runtime.commerce or not runtime.console:
        raise ServiceError("Сначала настройте Telegram и Remnawave в разделе настроек.")
    return runtime


def _actor(runtime):
    return runtime.web.actor()


def _optional_datetime(value):
    value = (value or "").strip()
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat()


def _common(controller):
    return {
        "bot_status": controller.get_status(),
        "all_settings_ok": all(
            get_setting(key)
            for key in ("telegram_bot_token", "telegram_bot_username", "admin_telegram_id")
        ),
    }


def register(app, controller):
    @app.route("/legal-documents", methods=["GET", "POST"])
    @login_required
    def legal_documents_page():
        runtime = _configured_runtime()
        editor = runtime.commerce.legal.editor()
        placeholder_docs, placeholder_contents = placeholder_legal_configuration(
            runtime.settings.webhook_base_url
        )
        existing = {item["document_type"]: item for item in editor["documents"]}
        defaults = {item["document_type"]: item for item in placeholder_docs}
        documents = {kind: existing.get(kind, defaults[kind]) for kind in ("offer", "privacy")}
        contents = editor["contents"]
        if not editor["configured"]:
            contents = placeholder_contents
        versions = {kind: documents[kind]["version"] for kind in documents}
        reason = ""
        if request.method == "POST":
            versions = {
                "offer": request.form.get("offer_version", "").strip(),
                "privacy": request.form.get("privacy_version", "").strip(),
            }
            reason = request.form.get("reason", "").strip()
            try:
                if request.form.get("confirm_documents") != "on":
                    raise DomainError(
                        "confirmation_required",
                        "Подтвердите, что документы проверены перед сохранением.",
                        400,
                    )
                contents = validate_legal_contents(
                    {
                        "offer": json.loads(request.form.get("offer_content", "null")),
                        "privacy": json.loads(request.form.get("privacy_content", "null")),
                    }
                )
                base_url = runtime.settings.webhook_base_url.rstrip("/")
                documents_payload = [
                    {
                        "document_type": kind,
                        "version": versions[kind],
                        "url": base_url + "/legal/" + kind,
                    }
                    for kind in ("offer", "privacy")
                ]
                runtime.console.bot_settings_update(
                    _actor(runtime),
                    "legal",
                    {
                        "documents": documents_payload,
                        "contents": contents,
                        "expected_revision": request.form.get("revision", ""),
                    },
                    reason,
                    confirmed=True,
                )
                flash("Документы и форматирование сохранены. Версии согласия обновлены.", "success")
                return redirect(url_for("legal_documents_page"))
            except (DomainError, ValueError, TypeError, json.JSONDecodeError) as error:
                flash(
                    error.message
                    if isinstance(error, DomainError)
                    else "Проверьте текст, форматирование и версии документов.",
                    "danger",
                )
                try:
                    contents = validate_legal_contents(
                        {
                            "offer": json.loads(request.form.get("offer_content", "null")),
                            "privacy": json.loads(request.form.get("privacy_content", "null")),
                        }
                    )
                except (DomainError, ValueError, TypeError, json.JSONDecodeError):
                    contents = editor["contents"] if editor["configured"] else placeholder_contents
        return render_template(
            "legal_documents.html",
            documents=documents,
            contents=contents,
            revision=editor["revision"],
            configured=editor["configured"],
            draft=editor.get("draft", False),
            reason=reason,
            bot_status=controller.get_status(),
            all_settings_ok=all(
                get_setting(key)
                for key in ("telegram_bot_token", "telegram_bot_username", "admin_telegram_id")
            ),
        )

    @app.get("/payments")
    @login_required
    def payments_page():
        runtime = _configured_runtime()
        page = max(1, request.args.get("page", 1, type=int))
        per_page = 30
        rows, total = runtime.web.transactions(page, per_page)
        stats = runtime.web.statistics()
        return render_template(
            "payments.html",
            payments=rows,
            total=total,
            current_page=page,
            total_pages=max(1, (total + per_page - 1) // per_page),
            stats=stats,
            **_common(controller),
        )

    @app.get("/referrals")
    @login_required
    def referrals_page():
        runtime = _configured_runtime()
        try:
            metric = request.args.get("metric", "rewards")
            result = runtime.console.bot_referrals(_actor(runtime), metric=metric, page=1, limit=50)
        except DomainError as error:
            flash(error.message, "danger")
            result = {"items": [], "total": 0, "metric": "rewards"}
        return render_template(
            "referrals.html",
            referrals=result["items"],
            referral_total=result["total"],
            metric=result["metric"],
            **_common(controller),
        )

    @app.route("/promocodes", methods=["GET", "POST"])
    @login_required
    def promocodes_page():
        runtime = _configured_runtime()
        actor = _actor(runtime)
        if request.method == "POST":
            try:
                limit = request.form.get("total_limit", "").strip()
                product_id = request.form.get("product_id", "").strip() or None
                reward_type = request.form.get("reward_type", "percent")
                values = {
                    "code": request.form.get("code", "").strip().upper(),
                    "reward_type": reward_type,
                    "enabled": request.form.get("enabled") == "on",
                    "audience": request.form.get("audience", "all"),
                    "per_account_limit": 1,
                    "total_limit": int(limit) if limit else None,
                    "starts_at": _optional_datetime(request.form.get("starts_at")),
                    "ends_at": _optional_datetime(request.form.get("ends_at")),
                }
                if reward_type == "percent":
                    values["percent"] = request.form.get("percent", "0").strip()
                elif reward_type == "fixed_rub":
                    values["amount_rub"] = request.form.get("amount_rub", "").strip()
                elif reward_type == "free_days":
                    values["reward_days"] = int(request.form.get("reward_days", "0"))
                    values["product_id"] = product_id
                runtime.admin.save_bot_promo(
                    actor,
                    values,
                    request.form.get("reason", ""),
                )
                flash("Промокод сохранён.", "success")
                return redirect(url_for("promocodes_page"))
            except (DomainError, ValueError) as error:
                flash(
                    error.message
                    if isinstance(error, DomainError)
                    else "Проверьте срок и количество активаций.",
                    "danger",
                )
        try:
            promos = runtime.admin.bot_promos(actor)
        except DomainError as error:
            flash(error.message, "danger")
            promos = []
        products = runtime.commerce.catalog().get("products", [])
        return render_template(
            "promocodes.html",
            promos=promos,
            products=products,
            **_common(controller),
        )

    @app.post("/promocodes/<code>/delete")
    @login_required
    def delete_promocode_route(code):
        try:
            runtime = _configured_runtime()
            runtime.admin.delete_bot_promo(_actor(runtime), code, request.form.get("reason", ""))
            flash("Промокод отключён. История его применений сохранена.", "success")
        except (DomainError, ServiceError) as error:
            flash(error.message if isinstance(error, DomainError) else str(error), "danger")
        return redirect(url_for("promocodes_page"))
