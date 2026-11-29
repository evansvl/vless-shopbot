"""Shared Remnawave client creation and cross-event-loop operation locks."""

import threading
from contextlib import asynccontextmanager

from shop_bot.core.exceptions import ServiceError
from shop_bot.db.settings import get_setting
from shop_bot.integrations.remnawave.client import RemnawaveClient


def remote_client():
    try:
        return RemnawaveClient(
            get_setting("remnawave_base_url") or "", get_setting("remnawave_api_token") or ""
        )
    except ValueError:
        raise ServiceError("Remnawave не настроен. Обратитесь в поддержку.") from None


_locks = {name: threading.Lock() for name in ("provisioning", "notifications")}


@asynccontextmanager
async def operation_lock(name="provisioning"):
    # The OS instance lock owns cross-process exclusion; these locks span event loops.
    lock = _locks[name]
    if not lock.acquire(blocking=False):
        raise ServiceError("Запрос уже обрабатывается. Пожалуйста, попробуйте позже.")
    try:
        yield
    finally:
        lock.release()
