"""Restart-safe private-chat menus and drafts. Financial truth remains in PostgreSQL."""

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from dataclasses import asdict
from time import time

from aiogram import BaseMiddleware
from aiogram.exceptions import TelegramAPIError
from redis.exceptions import RedisError

MAX_STATE_BYTES = 2_000_000
log = logging.getLogger(__name__)


class PersistentConversations(BaseMiddleware):
    """One-instance update serialization and bounded, owner-scoped Redis snapshots."""

    def __init__(self, app, redis, *, prefix="shopbot:conversations:"):
        self.app, self.redis, self.prefix = app, redis, prefix
        self._locks = {}

    @asynccontextmanager
    async def serialized(self, uid):
        # Count waiters so removing an idle lock never splits an active user's queue.
        lock, count = self._locks.get(uid, (asyncio.Lock(), 0))
        self._locks[uid] = (lock, count + 1)
        try:
            async with lock:
                yield
        finally:
            _, count = self._locks[uid]
            if count == 1:
                del self._locks[uid]
            else:
                self._locks[uid] = (lock, count - 1)

    def restore(self, uid, raw):
        from sunrise_bot.adapter import MenuAction
        from sunrise_bot.admin_flow import AdminDraft
        from sunrise_bot.promo_admin import Draft

        state = {"version": 1} if raw is None else json.loads(raw)
        if not isinstance(state, dict) or state.get("version") != 1:
            raise ValueError("conversation_version_invalid")
        moment = time()
        actions = {}
        for token, value in state.get("actions", {}).items():
            item = MenuAction(**value)
            if not isinstance(token, str) or not token.startswith("s:") or item.owner != uid:
                raise ValueError("conversation_owner_invalid")
            if item.expires > moment:
                actions[token] = item
        # Validate all data before replacing any of the running process's state.
        drafts = []
        for name, cls in (("promo", MenuAction), ("admin", AdminDraft), ("admin_promo", Draft)):
            value = state.get(name)
            item = cls(**value) if value else None
            drafts.append(item if item and item.expires > moment else None)
        generation = state.get("generation", 0)
        if type(generation) is not int or generation < 0:
            raise ValueError("conversation_generation_invalid")
        labels = state.get("labels", {})
        if not isinstance(labels, dict) or any(not isinstance(v, str) for v in labels.values()):
            raise ValueError("conversation_labels_invalid")
        self.clear(uid)
        self.app.actions.update(actions)
        self.app.presenter.fallback_labels.update({k: v for k, v in labels.items() if k in actions})
        self.app.checkout_generations[uid] = generation
        for mapping, draft in zip(self.draft_maps(), drafts, strict=True):
            if draft:
                mapping[uid] = draft

    def draft_maps(self):
        return (self.app.promo_inputs, self.app.admin_flow.drafts, self.app.admin_promos.drafts)

    def clear(self, uid):
        for token, item in list(self.app.actions.items()):
            if item.owner == uid:
                self.app.actions.pop(token, None)
                self.app.presenter.fallback_labels.pop(token, None)
        for mapping in (*self.draft_maps(), self.app.checkout_generations):
            mapping.pop(uid, None)
        # Never recover cached authorization from Redis; every action rechecks it.
        self.app.admin_flow.capabilities_by_uid.pop(uid, None)
        locks = getattr(self.app, "locks", {})
        if uid in locks and not locks[uid].locked():
            locks.pop(uid)

    def snapshot(self, uid):
        moment = time()
        actions = {
            token: asdict(item)
            for token, item in self.app.actions.items()
            if item.owner == uid and item.expires > moment
        }
        result = {
            "version": 1,
            "actions": actions,
            "labels": {
                key: label for key, label in self.app.presenter.fallback_labels.items() if key in actions
            },
            "generation": self.app.checkout_generations.get(uid, 0),
        }
        for name, mapping in zip(("promo", "admin", "admin_promo"), self.draft_maps(), strict=True):
            item = mapping.get(uid)
            result[name] = asdict(item) if item and item.expires > moment else None
        raw = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(raw.encode()) > MAX_STATE_BYTES:
            raise ValueError("conversation_too_large")
        return raw

    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        message = getattr(event, "message", event)
        if (
            user is None
            or user.is_bot
            or not self.app.safety.permits(user.id)
            or message is None
            or message.chat.type != "private"
            or message.chat.id != user.id
        ):
            return
        uid = str(user.id)
        async with self.serialized(uid):
            try:
                raw = await self.redis.get(self.prefix + uid)
                if raw is not None and len(raw if isinstance(raw, bytes) else raw.encode()) > MAX_STATE_BYTES:
                    raise ValueError("conversation_too_large")
                self.restore(uid, raw)
            except (RedisError, ValueError, TypeError, KeyError) as exc:
                # No business handler runs when its checkout/draft state cannot be recovered.
                log.warning(
                    "operation=conversation_restore telegram_id=%s error_type=%s", uid, type(exc).__name__
                )
                try:
                    options = {"show_alert": True} if hasattr(event, "data") else {}
                    await event.answer("Меню временно недоступно. Повторите позже.", **options)
                except TelegramAPIError:
                    pass
                return
            try:
                return await handler(event, data)
            finally:
                try:
                    await self.redis.set(self.prefix + uid, self.snapshot(uid), ex=self.app.menu_ttl)
                except (RedisError, ValueError, TypeError) as exc:
                    # A committed business result stays successful; PostgreSQL owns replay safety.
                    log.error(
                        "operation=conversation_save telegram_id=%s error_type=%s", uid, type(exc).__name__
                    )
                finally:
                    # Redis is authoritative; don't accumulate every customer's draft in memory.
                    self.clear(uid)
