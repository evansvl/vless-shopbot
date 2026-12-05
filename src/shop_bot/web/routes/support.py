"""Support tickets in the web admin: list, thread, answer, close (row 3.6a, spec 8.7).

The pages read and write through `shop_bot.standalone.support.SupportInbox`. An answer reaches
the customer in the bot through the outbox, with «Ответить».
"""

from flask import Response, flash, redirect, render_template, request, url_for

from shop_bot.core.exceptions import ServiceError
from shop_bot.standalone.support import STATUS_LABELS, inbox_for
from shop_bot.web.routes.commerce_admin import _common, _configured_runtime
from shop_bot.web.security import login_required
from vless_shopbot_core.errors import DomainError, NotFound

FILTERS = ("open", "answered", "closed")


def _inbox():
    runtime = _configured_runtime()
    return inbox_for(runtime), runtime.web.actor()


def _status(value):
    return value if value in FILTERS else None


def register(app, controller):
    @app.get("/support")
    @login_required
    def support_page():
        inbox, _ = _inbox()
        status = _status(request.args.get("status", "open"))
        return render_template(
            "support/index.html",
            tickets=inbox.list(status),
            counts=inbox.counts(),
            status=status,
            labels=STATUS_LABELS,
            **_common(controller),
        )

    @app.get("/support/<ticket_id>")
    @login_required
    def support_ticket_page(ticket_id):
        inbox, _ = _inbox()
        try:
            ticket, thread = inbox.thread(ticket_id)
        except NotFound as error:
            flash(error.message, "danger")
            return redirect(url_for("support_page"))
        return render_template(
            "support/ticket.html", ticket=ticket, thread=thread, **_common(controller)
        )

    @app.post("/support/<ticket_id>/reply")
    @login_required
    def support_reply_route(ticket_id):
        try:
            inbox, actor = _inbox()
            inbox.reply(ticket_id, request.form.get("body", ""), str(actor))
            flash("Ответ отправлен в бот. Отметка о доставке появится в переписке.", "success")
        except (DomainError, ServiceError) as error:
            flash(error.message if isinstance(error, DomainError) else str(error), "danger")
        return redirect(url_for("support_ticket_page", ticket_id=ticket_id))

    @app.post("/support/<ticket_id>/close")
    @login_required
    def support_close_route(ticket_id):
        try:
            inbox, actor = _inbox()
            closed = inbox.close(ticket_id, str(actor))
            flash(
                "Обращение закрыто, пользователь получит уведомление."
                if closed
                else "Обращение уже было закрыто.",
                "success",
            )
        except (DomainError, ServiceError) as error:
            flash(error.message if isinstance(error, DomainError) else str(error), "danger")
        return redirect(url_for("support_ticket_page", ticket_id=ticket_id))

    @app.get("/support/<ticket_id>/files/<int:message_id>")
    @login_required
    def support_file(ticket_id, message_id):
        try:
            inbox, _ = _inbox()
            content, name = inbox.download(ticket_id, message_id)
        except (DomainError, ServiceError) as error:
            flash(error.message if isinstance(error, DomainError) else str(error), "danger")
            return redirect(url_for("support_ticket_page", ticket_id=ticket_id))
        safe = "".join(c for c in name if c.isalnum() or c in "._-") or "file"
        return Response(
            content,
            mimetype="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{safe}"'},
        )
