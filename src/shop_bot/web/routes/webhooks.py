import asyncio
import logging

from flask import request

from shop_bot.core.exceptions import ServiceError
from shop_bot.integrations.payments import WEBHOOK_PROVIDERS
from shop_bot.integrations.payments.common import PaymentError
from shop_bot.integrations.remnawave.webhooks import WebhookRejected
from shop_bot.services.device_notifications import accept as accept_device_event
from shop_bot.services.payments import accept_webhook

log = logging.getLogger(__name__)


def register(app, csrf, controller):
    @app.post("/telegram-webhook")
    @csrf.exempt
    def telegram_webhook():
        name = request.args.get("bot", "")
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return "Invalid update", 400
        status = controller.receive_webhook(
            name, data, request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        )
        return ("OK", 200) if status == 200 else ("Rejected", status)

    @app.post("/remnawave-webhook")
    @csrf.exempt
    def remnawave_webhook():
        try:
            from shop_bot.port.context import current

            if runtime := current():
                if not runtime.commerce:
                    return "Not configured", 503
                from vless_shopbot_core.errors import DomainError

                try:
                    runtime.events.accept(request.get_data(), dict(request.headers))
                except DomainError as error:
                    return "Rejected", 403 if error.status in {400, 401, 403} else error.status
                return "OK", 200
            accept_device_event(
                request.get_data(), request.headers.get("X-Remnawave-Signature", "")
            )
            return "OK", 200
        except WebhookRejected:
            return "Rejected", 403
        except (ValueError, TypeError, KeyError):
            return "Invalid event", 400
        except Exception as exc:
            log.error("operation=remnawave_webhook error_type=%s", type(exc).__name__)
            return "Temporary error", 503

    def handler(provider):
        def receive():
            raw = request.get_data()
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                return "Invalid JSON", 400
            try:
                asyncio.run(accept_webhook(provider, data, raw, headers=dict(request.headers)))
                return "OK", 200
            except (PaymentError, ServiceError):
                log.warning("operation=webhook provider=%s rejected=true", provider)
                return "Rejected", 403
            except (KeyError, TypeError, ValueError):
                return "Invalid notification", 400
            except Exception as exc:
                log.error(
                    "operation=webhook provider=%s error_type=%s", provider, type(exc).__name__
                )
                return "Temporary error", 503

        return receive

    for provider in WEBHOOK_PROVIDERS:
        route = provider
        view = csrf.exempt(handler(provider))
        app.add_url_rule(
            "/" + route + "-webhook", route + "_webhook_handler", view, methods=["POST"]
        )
