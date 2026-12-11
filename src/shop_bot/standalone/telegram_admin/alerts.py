"""«Устройство отвязано» alerts to the owner from the core bot (row 3.7).

The same queue and states as the old `BotApplication.deliver_owner_alerts`
(the shipap bot's `adapter.py`): `BotAdmin` lists and claims `owner_device_unlink` jobs of the owner
the process started with, a sent alert is acknowledged, a failed one keeps the old outcome
(403 or a guard refusal → `blocked`, 429 → `pending` again, anything else → `review`, never
resent). The text is the old one with every customer value escaped, and it ends with the
internal user ID. The buttons are the old ones as stable callbacks (design 9): «Предупредить»
and «Блокировать отвязку» carry the unlink event, «Карточка пользователя» the account; each
opens a confirmation in the Telegram admin (`moderation.py`), nothing changes on the press.
"""

from __future__ import annotations

import asyncio
import html
import logging
import time
from typing import Any
from uuid import UUID

from vless_shopbot_core.middleware import UpdateContext
from vless_shopbot_core.models import Button

from .render import icon_label

log = logging.getLogger(__name__)

SEND_TIMEOUT = 10
"""Seconds one `sendMessage` may take, well inside the 5-minute claim of the job."""


def alert_text(payload: dict[str, Any]) -> str:
    """Telegram HTML of one alert; every value from the payload is escaped."""
    target = str(payload["account_id"])
    identity = (
        "@" + str(payload["telegram_username"])
        if payload.get("telegram_username")
        else str(payload.get("telegram_id") or payload.get("email") or target)
    )
    device = str(payload.get("device_name") or "Название недоступно")[:120]
    lines = [
        ("Пользователь", identity),
        ("Telegram ID", payload.get("telegram_id") or "не привязан"),
        ("Устройство", device),
        (
            f"Отвязки за {payload.get('month', 'текущий месяц')} · МСК",
            payload.get("unlink_month", 0),
        ),
        ("За всё время", payload.get("unlink_total", 0)),
        (
            "По одному · за месяц",
            f"{payload.get('unlink_individual_month', 0)} · всего: "
            f"{payload.get('unlink_individual_total', 0)}",
        ),
        (
            "Все устройства · за месяц",
            f"{payload.get('unlink_bulk_month', 0)} · всего: {payload.get('unlink_bulk_total', 0)}",
        ),
        (
            "Предупреждения",
            f"{payload.get('current_warnings', 0)}/2 · всего: {payload.get('total_warnings', 0)}",
        ),
    ]
    body = "\n".join(f"{html.escape(label)}: {html.escape(str(value))}" for label, value in lines)
    return (
        "<b>Устройство отвязано</b>\n\n"
        f"{body}\n"
        "Блокировка относится только к отвязке устройств.\n"
        f"Внутренний ID: <code>{html.escape(target)}</code>"
    )


def alert_buttons(payload: dict[str, Any]) -> list[list[Button]]:
    """«Предупредить», «Блокировать отвязку» and «Карточка пользователя» (`adapter.py`).

    The event buttons need the payload's unlink event id, the card button a numeric account.
    """
    rows = []
    try:
        event = str(UUID(str(payload.get("unlink_event_id"))))
    except ValueError:
        event = None
    if event is not None:
        rows += [
            [
                UpdateContext.stable_button(
                    icon_label("warn", "Предупредить"), "adm.unlink.warn", event
                )
            ],
            [
                UpdateContext.stable_button(
                    icon_label("block", "Блокировать отвязку"),
                    "adm.unlink.block",
                    event,
                    style="danger",
                )
            ],
        ]
    account = str(payload.get("account_id") or "")
    if account.isdecimal() and len(account) <= 19:
        rows.append(
            [
                UpdateContext.stable_button(
                    icon_label("profile", "Карточка пользователя"), "adm.user", account
                )
            ]
        )
    return rows


class DeviceAlerts:
    """Sends the owner's pending device alerts through `bot`."""

    def __init__(self, console: Any, commerce: Any, bot: Any, owner: object):
        self.console, self.commerce, self.bot, self.owner = console, commerce, bot, owner

    async def deliver(
        self, limit: int = 10, *, deadline: float | None = None, send_timeout: float = SEND_TIMEOUT
    ) -> int:
        """Sends up to `limit` alerts; stops at the first failure, as the old bot did.

        With a `deadline` (`time.monotonic()`), an alert is claimed only while one send timeout
        is left, so a round never leaves one `in_flight` (its outcome would become unknown).
        """
        from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter

        owner = str(self.owner or "")
        if not owner.isdecimal() or self.console is None:
            return 0
        account = await asyncio.to_thread(self.commerce.resolve_telegram, int(owner))
        actor = account["id"]
        pending = await asyncio.to_thread(self.console.pending_owner_alerts, actor, limit=limit)
        count = 0
        for item in pending.get("items", []):
            if str(item.get("target_id")) != owner:
                continue
            if deadline is not None and deadline - time.monotonic() < send_timeout:
                break
            item = await asyncio.to_thread(self.console.claim_owner_alert, actor, item["id"])
            if item is None:
                continue
            try:
                await self.bot.send_message(
                    int(owner),
                    alert_text(item["payload"]),
                    parse_mode="HTML",
                    reply_markup=UpdateContext.keyboard(alert_buttons(item["payload"])),
                    request_timeout=send_timeout,
                )
            except Exception as error:  # noqa: BLE001 -- record the outcome, never resend blindly
                state, retry_after = "review", None
                if (
                    isinstance(error, TelegramRetryAfter)
                    and type(error.retry_after) is int
                    and 1 <= error.retry_after <= 3600
                ):
                    state, retry_after = "pending", error.retry_after
                elif isinstance(error, (TelegramForbiddenError, PermissionError)):
                    state = "blocked"
                log.warning(
                    "operation=device_alert result=%s error_type=%s", state, type(error).__name__
                )
                await asyncio.to_thread(
                    self.console.fail_owner_alert,
                    actor,
                    item["id"],
                    state=state,
                    retry_after=retry_after,
                )
                break
            await asyncio.to_thread(self.console.acknowledge_owner_alert, actor, item["id"])
            count += 1
        return count
