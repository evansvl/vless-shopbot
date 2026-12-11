"""Subscriptions of the customer: list, card, connection, QR, link reset and devices (row 3.3).

Spec 8.3 («Мои подписки (N)», «карточка подписки»), 4.4 («новая ссылка», «устройства»), 5.6 and
the behaviour of the current bot (`sunrise_bot.adapter`: `subscriptions`, `subscription`,
`connect`, `connection_qr`, `devices_screen`, revoke and rotate):

- the list (`subscriptions`, the stable `a:subscriptions` of old notices and `/subscriptions`)
  opens the card directly when there is one subscription, unless «Назад» asks for the list;
- «Устройства» of the profile opens the list with `origin=profile`: the list and the card keep
  it, so «Назад» leads back to the profile and not to the main menu (plan 10.16, Б3);
- the card shows the tariff, term, device limit and state and, where the backend keeps them
  (port `SubscriptionExtrasSource`), the traffic of the panel's last report. Its «Продлить»,
  «Повысить тариф», «Понизить тариф» and the devices screen's «Докупить устройство» are stable
  buttons `a:renew|upgrade|downgrade|extra_devices:<id>` that `purchase` handles with
  `OnStable(..., owner="subscription")`, like the «Продлить» of a reminder;
- «Сбросить ссылку» (on the card, spec 8.3, and on the devices screen) asks for confirmation; the confirmation button carries the request key of
  the screen that drew it, so a second tap does not reset the link twice;
- devices come from the panel (`PanelBackend.devices`) and are removed after a confirmation
  (`remove_devices`: done in hosted, queued with moderation in standalone); the owner's ban on
  removing devices (standalone) shows the old refusal screen;
- the trial is started by the main menu (row 3.2), which shows its card through the
  `subscription` view of this module;
- an imported subscription is claimed by its old link only where the capability `claim` exists.
"""

from __future__ import annotations

import html
import math
import re
from io import BytesIO
from typing import Any

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from ..conversations import Action, Expecting, OnAction, OnStable
from ..errors import Conflict, Forbidden, LimitReached, NotFound, TemporaryFailure
from ..middleware import UpdateContext
from ..models import Button, Device, Subscription, SubscriptionExtras
from ..texts import html_escape
from . import ScreenDeps
from .support import contact_rows
from .ui import card, days_left, label, moment, nav_row

__all__ = [
    "CARD",
    "DOWNGRADE",
    "EXTRA_DEVICES",
    "RENEW",
    "SECTION",
    "UPGRADE",
    "refuse_held",
    "register",
    "show_card",
    "show_if_held",
]

SECTION = "subscriptions"
"""Menu action of the list, also the stable action of old notices (`notice:subscriptions`)."""
CARD = "subscription"
"""Menu action of the card and the name of its view in `ScreenDeps.views`."""
CONNECT = "connect"
QR = "connection_qr"
DEVICES = "devices"
REVOKE_CONFIRM = "revoke_confirm"
REVOKE = "revoke"
ROTATE_CONFIRM = "rotate_confirm"
ROTATE = "rotate"
CLAIM = "claim"
CLAIM_INPUT = "claim_link"

# Stable actions of the card that `purchase` handles; the id is the subscription's.
RENEW = "renew"
UPGRADE = "upgrade"
DOWNGRADE = "downgrade"
EXTRA_DEVICES = "extra_devices"

PROFILE = "profile"
"""The only `origin` of the list and the card: «Устройства» of the profile (plan 10.16, Б3)."""

PAGE = 5
"""Devices per page, as in the current bot."""
BULK_LIMIT = 100
"""«Отключить все» is offered for at most this many devices (the panel's own limit)."""
QR_FILENAME = "vpn-qr.png"
URL_LIMIT = 2048
OLD_LINK = re.compile(r"\s*(?:https?://|vless://)\S+\s*\Z")
"""A message that is one old subscription link or `vless://` key: a claim (spec 4.10)."""
_TAG = re.compile(r"<[^>]+>")


def register(router: Router, deps: ScreenDeps) -> None:
    """The list, card, connection, devices and link reset screens; the `subscription` view."""
    deps.views[CARD] = show_card
    screens = Router(name="subscriptions")
    screens.message.register(on_command, Command("subscriptions"))
    screens.message.register(on_claim_link, Expecting(CLAIM_INPUT))
    screens.message.register(on_claim_link, F.text.regexp(OLD_LINK), _claims)
    callbacks = screens.callback_query
    callbacks.register(on_list, OnAction(SECTION))
    callbacks.register(on_list, OnStable(SECTION))
    callbacks.register(on_card, OnAction(CARD))
    callbacks.register(on_connect, OnAction(CONNECT))
    callbacks.register(on_qr, OnAction(QR))
    callbacks.register(on_devices, OnAction(DEVICES))
    callbacks.register(on_revoke_confirm, OnAction(REVOKE_CONFIRM))
    callbacks.register(on_revoke, OnAction(REVOKE))
    callbacks.register(on_rotate_confirm, OnAction(ROTATE_CONFIRM))
    callbacks.register(on_rotate, OnAction(ROTATE))
    callbacks.register(on_claim, OnAction(CLAIM))
    router.include_router(screens)


# Handlers


async def on_command(message: Message, ctx: UpdateContext) -> None:
    await show_list(ctx)


async def on_list(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    await show_list(ctx, show_all=bool(action.data.get("show_list")), origin=_origin(action))


async def on_card(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    await show_card(ctx, await _subscription(ctx, action), origin=_origin(action))


async def on_connect(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    subscription = await _subscription(ctx, action)
    url = None if _closed(subscription) else await _link(ctx, subscription)
    texts = ctx.texts
    rows: list[list[Button]] = []
    if url is None:
        body = texts("connect_unavailable")
    else:
        body = (
            f"{texts('connect_instructions')}\n\n{texts('connect_copy')}\n\n"
            f"<code>{html_escape(url)}</code>"
        )
        qr = ctx.button(label("link", texts("button_qr")), QR, style="primary", sid=subscription.id)
        rows += [[qr], [ctx.link_button(label("connect", texts("button_open_subscription")), url)]]
    rows.append(nav_row(ctx, CARD, sid=subscription.id))
    await ctx.show(card("connect_heading", texts("connect_title"), body), rows)


async def on_qr(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    subscription = await _subscription(ctx, action)
    url = None if _closed(subscription) else await _link(ctx, subscription)
    if url is None:
        raise Conflict(_plain(ctx.texts("connection_link_unavailable")), "connection_unavailable")
    chat_id = ctx.chat_id if ctx.chat_id is not None else ctx.user.id if ctx.user else None
    if chat_id is None:
        return
    await ctx.bot.send_photo(
        chat_id=chat_id,
        photo=BufferedInputFile(_qr_png(url), filename=QR_FILENAME),
        caption=ctx.texts("qr_caption"),
    )


async def on_devices(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    subscription = await _subscription(ctx, action)
    await show_devices(ctx, subscription, page=_int(action.data.get("page")))


async def on_revoke_confirm(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    subscription = _changeable(ctx, await _subscription(ctx, action))
    hwids = _hwids(action)
    texts = ctx.texts
    text = card(
        "subscription_heading",
        texts("revoke_confirm_title"),
        texts("revoke_confirm_body", n=len(hwids)),
    )
    confirm = ctx.button(
        label("revoke", texts("button_revoke_confirm")),
        REVOKE,
        style="danger",
        sid=subscription.id,
        hwids=hwids,
        bulk=bool(action.data.get("bulk")),
        key=ctx.request_key("revoke"),
    )
    await ctx.show(text, [[confirm], nav_row(ctx, DEVICES, sid=subscription.id)])


async def on_revoke(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    subscription = _changeable(ctx, await _subscription(ctx, action))
    texts = ctx.texts
    key = action.data.get("key")
    if not isinstance(key, str):
        raise NotFound()
    try:
        # The key of the confirmation screen: a second tap sends the same request.
        outcome = await ctx.backends.panel.remove_devices(
            ctx.scope, subscription, _hwids(action), bool(action.data.get("bulk")), key
        )
    except Forbidden as error:
        if error.code != "device_unlink_blocked":
            raise
        # The owner's moderation ban (standalone), shown as the old bot showed it.
        text = card("error_heading", texts("error_title"), texts("devices_unlink_blocked"))
        await ctx.show(text, [nav_row(ctx, DEVICES, sid=subscription.id)])
        return
    except TemporaryFailure:
        # The port sent nothing (ports.py). A repeat of the press minutes later would unlink
        # behind the customer's back, so they are told and choose again (row 3.8).
        text = card("error_heading", texts("error_title"), texts("devices_panel_unavailable"))
        await ctx.show(text, [nav_row(ctx, DEVICES, sid=subscription.id)])
        return
    except Conflict as error:
        if error.code != "panel_review_required":
            raise
        text = card("error_heading", texts("error_title"), texts("devices_unlink_review"))
        await ctx.show(text, [*contact_rows(ctx), nav_row(ctx, DEVICES, sid=subscription.id)])
        return
    body = {"done": "revoke_done", "pending": "operation_pending", "review": "operation_review"}
    refresh = ctx.button(
        label("order", texts("button_refresh_status")), DEVICES, sid=subscription.id
    )
    await ctx.show(
        card("devices_heading", texts("devices_title"), texts(body[outcome])),
        [[refresh], nav_row(ctx, CARD, sid=subscription.id)],
    )


async def on_rotate_confirm(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    subscription = _changeable(ctx, await _subscription(ctx, action))
    texts = ctx.texts
    confirm = ctx.button(
        label("link_confirm", texts("button_rotate_confirm")),
        ROTATE,
        sid=subscription.id,
        key=ctx.request_key("rotate"),
        back=_back_from_link(action),
    )
    text = card("subscription_heading", texts("rotate_confirm_title"), texts("rotate_confirm_body"))
    await ctx.show(text, [[confirm], nav_row(ctx, _back_from_link(action), sid=subscription.id)])


async def on_rotate(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    subscription = _changeable(ctx, await _subscription(ctx, action))
    key = action.data.get("key")
    if not isinstance(key, str):
        raise NotFound()
    await ctx.backends.subscriptions.request_new_link(
        ctx.scope, _customer_id(ctx), subscription.id, key
    )
    texts = ctx.texts
    refresh = ctx.button(
        label("order", texts("button_refresh_status")),
        _back_from_link(action),
        sid=subscription.id,
    )
    await ctx.show(
        card("subscription_heading", texts("rotate_title"), texts("operation_pending")),
        [[refresh], nav_row(ctx, CARD, sid=subscription.id)],
    )


async def on_claim(query: CallbackQuery, ctx: UpdateContext) -> None:
    if "claim" not in await ctx.backends.catalog.capabilities(ctx.scope):
        await show_list(ctx, show_all=True)
        return
    ctx.conversation.expect(CLAIM_INPUT)
    await _claim_screen(ctx, "claim_prompt")


async def on_claim_link(message: Message, ctx: UpdateContext) -> None:
    link = (message.text or "").strip()
    if not link:
        await _claim_screen(ctx, "claim_prompt")
        return
    try:
        result = await ctx.backends.subscriptions.claim(
            ctx.scope, _customer_id(ctx), link, ctx.request_key()
        )
    except LimitReached:
        ctx.conversation.finish()
        await _claim_screen(ctx, "claim_limit")
        return
    if result.status != "claimed" or result.subscription is None:
        await _claim_screen(ctx, "claim_not_found")
        return
    ctx.conversation.finish()
    claimed = result.subscription
    texts = ctx.texts
    open_card = ctx.button(
        label("subscription", _title(ctx, claimed)), CARD, style="primary", sid=claimed.id
    )
    await ctx.show(
        card("link_heading", texts("button_claim"), texts("claim_done", n=claimed.seq)),
        [[open_card], nav_row(ctx, SECTION, show_list=True)],
    )


# Screens


async def show_list(
    ctx: UpdateContext, *, show_all: bool = False, origin: str | None = None
) -> None:
    """«Мои подписки»: the card itself when there is one subscription and `show_all` is off.

    With `origin` «Назад» goes back to that screen (the profile) instead of the main menu."""
    ctx.conversation.finish()
    texts = ctx.texts
    subscriptions = await ctx.backends.subscriptions.list(ctx.scope, _customer_id(ctx))
    if len(subscriptions) == 1 and not show_all:
        await show_card(ctx, subscriptions[0], origin=origin, single=origin is not None)
        return
    if not subscriptions:
        # Someone moved here by an import (spec 4.10) lands on this screen: offer the claim.
        add = ctx.button(label("purchase", texts("button_add_subscription")), "catalog")
        text = card(
            "subscription_heading", texts("subscriptions_title_short"), texts("no_subscriptions")
        )
        await ctx.show(text, [[add], *await _claim_rows(ctx), nav_row(ctx)])
        return
    names = _names(ctx, subscriptions)
    from_origin = {"origin": origin} if origin else {}
    rows = [
        [
            ctx.button(
                label("subscription", _list_label(ctx, names, s)), CARD, sid=s.id, **from_origin
            )
        ]
        for s in subscriptions
    ]
    text = card("subscription_heading", texts("subscriptions_title"), texts("subscriptions_choose"))
    await ctx.show(text, [*rows, nav_row(ctx, origin or "main")])


def _list_label(ctx: UpdateContext, names: dict[str, str], subscription: Subscription) -> str:
    """The days left, or the state of a held subscription (row 3.8): its days do not count."""
    name = names[subscription.id]
    if not _held(subscription):
        left = days_left(ctx.now(), subscription.expires_at)
        return ctx.texts("subscription_button", name=name, days_left=left)
    archived = subscription.retention == "archived"
    state = ctx.texts("subscription_state_archived" if archived else "subscription_state_review")
    return ctx.texts("subscription_button_held", name=name, status=state)


async def show_card(
    ctx: UpdateContext,
    subscription: Subscription,
    *,
    origin: str | None = None,
    single: bool = False,
) -> None:
    """The card of one subscription; the `subscription` view other modules open (row 3.2).

    `origin`: the screen the list was opened from; `single`: the list was skipped, so «Назад»
    goes straight to `origin`."""
    texts = ctx.texts
    back = _card_back(ctx, origin, single)
    if _held(subscription):
        await _show_held_card(ctx, subscription, back)
        return
    lines = [
        texts(
            "subscription_card",
            product=subscription.tariff_title or texts("tariff_unknown"),
            expires_at=moment(ctx, subscription.expires_at),
            devices=subscription.device_limit or texts("devices_unlimited"),
            status=texts(
                "subscription_active" if subscription.status == "active" else "subscription_expired"
            ),
        )
    ]
    extras = await _extras(ctx, subscription)
    if extras is not None:
        lines.append(
            texts(
                "subscription_traffic",
                traffic=_traffic(ctx, extras.traffic_bytes),
                limit=_traffic(ctx, extras.traffic_limit_bytes),
            )
        )
        lines.append(_observed(ctx, extras))
    name = _name(ctx, subscription)
    if name != _title(ctx, subscription):
        lines.insert(1, texts("subscription_name", name=name))
    if _rotating(subscription):
        lines.append(_rotation_line(ctx, subscription))
    text = f"<b>{html_escape(_title(ctx, subscription))}</b>\n\n" + "\n".join(lines)

    sid = subscription.id
    rows: list[list[Button]] = []
    # Support goes through tickets, the extra contact under the button (spec 8.7).
    rows.extend(contact_rows(ctx))
    rows.append(
        [ctx.button(label("connect", texts("button_connect")), CONNECT, style="primary", sid=sid)]
    )
    rows.append([ctx.stable_button(label("periods", texts("button_renew")), RENEW, sid)])
    # Spec 8.3 «карточка подписки»: «Сбросить ссылку»; with a device limit «Устройства» and
    # the extra device when the tariff has its price.
    if subscription.device_limit > 0:
        rows.append([ctx.button(label("devices", texts("button_devices")), DEVICES, sid=sid)])
        if await _sells_devices(ctx, subscription):
            add = label("device_add", texts("button_device_add"))
            rows.append([ctx.stable_button(add, EXTRA_DEVICES, sid)])
    higher, lower = await _tariff_moves(ctx, subscription)
    if higher:
        rows.append([ctx.stable_button(label("upgrade", texts("button_upgrade")), UPGRADE, sid)])
    if lower:
        rows.append(
            [ctx.stable_button(label("downgrade", texts("button_downgrade")), DOWNGRADE, sid)]
        )
    if not _rotating(subscription):
        rotate = label("link", texts("button_rotate"))
        rows.append([ctx.button(rotate, ROTATE_CONFIRM, sid=sid, back=CARD)])
    rows.append(back)
    await ctx.show(text, rows)


def _card_back(ctx: UpdateContext, origin: str | None, single: bool) -> list[Button]:
    """«Назад» of the card: the list, kept with its origin, or the origin itself."""
    if origin is None:
        return nav_row(ctx, SECTION, show_list=True)
    if single:
        return nav_row(ctx, origin)
    return nav_row(ctx, SECTION, show_list=True, origin=origin)


async def _show_held_card(
    ctx: UpdateContext, subscription: Subscription, back: list[Button] | None = None
) -> None:
    """A subscription held for deletion from the panel, or deleted from it (row 3.8): its
    tariff and state, the retention text, support and «Назад»; no panel data, no action."""
    texts = ctx.texts
    status = "subscription_state_archived" if subscription.retention == "archived" else None
    held = texts(
        "subscription_held_card",
        product=subscription.tariff_title or texts("tariff_unknown"),
        status=texts(status or "subscription_state_review"),
    )
    text = (
        f"<b>{html_escape(_title(ctx, subscription))}</b>\n\n{held}\n\n"
        f"{_retention_text(ctx, subscription)}"
    )
    back = back or nav_row(ctx, SECTION, show_list=True)
    await ctx.show(text, [*contact_rows(ctx), back])


async def show_devices(ctx: UpdateContext, subscription: Subscription, *, page: int = 0) -> None:
    """Devices from the panel, five per page, with removal, link reset and «Докупить»."""
    texts = ctx.texts
    sid = subscription.id
    if _held(subscription):
        # Row 3.8: nothing is read from the panel for a held subscription.
        body = _retention_text(ctx, subscription)
        await ctx.show(
            card("devices_heading", texts("devices_title"), body), [nav_row(ctx, CARD, sid=sid)]
        )
        return
    devices = await ctx.backends.panel.devices(ctx.scope, subscription)
    pages = max(1, math.ceil(len(devices) / PAGE))
    page = min(max(page, 0), pages - 1)
    shown = devices[page * PAGE : (page + 1) * PAGE]

    limit = subscription.device_limit or texts("devices_unlimited")
    names = "\n".join(html_escape(_device_name(device)[:100]) for device in shown)
    body = f"{texts('devices_limit', limit=limit)}\n{names or texts('devices_none')}"
    extras = await _extras(ctx, subscription)
    if extras is not None:
        traffic = texts("devices_traffic", traffic=_traffic(ctx, extras.traffic_bytes))
        body += f"\n\n{traffic}\n{_observed(ctx, extras)}"
    rotating = _rotating(subscription)
    if rotating:
        body += f"\n\n{_rotation_line(ctx, subscription)}"

    # While «Сбросить ссылку» runs or waits for the owner, nothing is unlinked or reset again.
    rows: list[list[Button]] = [
        [
            ctx.button(
                label("revoke_confirm", texts("button_revoke", device=_device_name(device)[:80])),
                REVOKE_CONFIRM,
                style="danger",
                sid=sid,
                hwids=[device.hwid],
            )
        ]
        for device in ([] if rotating else shown)
    ]
    if 1 <= len(devices) <= BULK_LIMIT and not rotating:
        rows.append(
            [
                ctx.button(
                    label("revoke", texts("button_revoke_all")),
                    REVOKE_CONFIRM,
                    style="danger",
                    sid=sid,
                    hwids=[device.hwid for device in devices],
                    bulk=True,
                )
            ]
        )
    if not rotating:
        rotate = label("link", texts("button_rotate"))
        rows.append([ctx.button(rotate, ROTATE_CONFIRM, sid=sid, back=DEVICES)])
    rows.append(
        [ctx.button(label("order", texts("button_refresh_list")), DEVICES, sid=sid, page=page)]
    )
    if await _sells_devices(ctx, subscription):
        add = label("device_add", texts("button_device_add"))
        rows.append([ctx.stable_button(add, EXTRA_DEVICES, sid)])
    paging = []
    if page > 0:
        paging.append(
            ctx.button(label("downgrade", texts("button_prev")), DEVICES, sid=sid, page=page - 1)
        )
    if page + 1 < pages:
        paging.append(
            ctx.button(label("upgrade", texts("button_next")), DEVICES, sid=sid, page=page + 1)
        )
    if paging:
        rows.append(paging)
    rows.append(nav_row(ctx, CARD, sid=sid))
    await ctx.show(card("devices_heading", texts("devices_title"), body), rows)


# Helpers


def _customer_id(ctx: UpdateContext) -> str:
    if ctx.customer is None:
        raise NotFound()
    return ctx.customer.id


async def _subscription(ctx: UpdateContext, action: Action) -> Subscription:
    """The customer's subscription named by the button; another customer's is `NotFound`."""
    sid = action.data.get("sid")
    if not isinstance(sid, str):
        raise NotFound()
    found = await ctx.backends.subscriptions.get(ctx.scope, _customer_id(ctx), sid)
    if found is None:
        raise NotFound()
    return found


def _origin(action: Action) -> str | None:
    """The screen «Назад» returns to; anything but the profile is the default."""
    return PROFILE if action.data.get("origin") == PROFILE else None


def _held(subscription: Subscription) -> bool:
    """Held for deletion from the panel or deleted from it; an unknown value counts (3.8)."""
    return subscription.retention != "none"


def _rotating(subscription: Subscription) -> bool:
    """A «Сбросить ссылку» runs or waits for the owner; an unknown value counts (3.8)."""
    return subscription.rotation != "none"


def _closed(subscription: Subscription) -> bool:
    """No link is handed out: held, or the link is being replaced."""
    return _held(subscription) or _rotating(subscription)


def _retention_text(ctx: UpdateContext, subscription: Subscription) -> str:
    known = ("pending", "in_flight", "review", "archived")
    state = subscription.retention if subscription.retention in known else "review"
    return ctx.texts(f"retention_{state}")


def _rotation_line(ctx: UpdateContext, subscription: Subscription) -> str:
    return ctx.texts(
        "rotation_pending" if subscription.rotation == "pending" else "rotation_review"
    )


def refuse_held(ctx: UpdateContext, subscription: Subscription) -> Subscription:
    """Refuses any change of a held subscription before a port is asked (row 3.8): a button
    of an older screen, or an order started before the hold, must not reach the port."""
    if _held(subscription):
        raise Conflict(_plain(_retention_text(ctx, subscription)), "subscription_held")
    return subscription


async def show_if_held(ctx: UpdateContext, subscription: Subscription) -> bool:
    """Shows the held card of a held subscription; False, and nothing shown, otherwise."""
    if not _held(subscription):
        return False
    await _show_held_card(ctx, subscription)
    return True


def _changeable(ctx: UpdateContext, subscription: Subscription) -> Subscription:
    """Refuses an unlink or a link reset of a held subscription or during a reset, before the
    port is asked (row 3.8): a button of an older screen must not start one."""
    refuse_held(ctx, subscription)
    if _rotating(subscription):
        raise Conflict(_plain(ctx.texts("rotation_in_progress")), "credential_rotation_pending")
    return subscription


async def _extras(ctx: UpdateContext, subscription: Subscription) -> SubscriptionExtras | None:
    """What the backend keeps about the subscription beyond spec 3.3; None without the port."""
    port = ctx.backends.extras
    if port is None:
        return None
    return await port.subscription_extras(ctx.scope, _customer_id(ctx), subscription.id)


async def _link(ctx: UpdateContext, subscription: Subscription) -> str | None:
    """The subscription link while it is a usable https link (spec 4.12)."""
    info = await ctx.backends.subscriptions.connection(
        ctx.scope, _customer_id(ctx), subscription.id
    )
    url = info.url
    if not url or not url.startswith("https://") or len(url.encode()) > URL_LIMIT:
        return None
    return url


async def _tariff_moves(ctx: UpdateContext, subscription: Subscription) -> tuple[bool, bool]:
    """Whether a higher and a lower tariff can be chosen now (spec 4.4, capability)."""
    if subscription.tariff_id is None or subscription.status != "active":
        return False, False
    scope, customer_id = ctx.scope, _customer_id(ctx)
    catalog = ctx.backends.catalog
    if "tariff_change" not in await catalog.capabilities(scope):
        return False, False
    tariffs = await catalog.tariffs(scope, customer_id, "new", None)
    current = next((t for t in tariffs if t.id == subscription.tariff_id), None)
    if current is None:
        return False, False
    targets = await catalog.tariffs(scope, customer_id, "change", subscription.id)
    level = current.tier_level
    return (
        any(t.tier_level > level for t in targets),
        any(t.tier_level < level for t in targets),
    )


async def _sells_devices(ctx: UpdateContext, subscription: Subscription) -> bool:
    """«Докупить устройство»: the tariff has a limit and a price per device (spec 8.3)."""
    if subscription.device_limit <= 0 or subscription.status != "active":
        return False
    scope = ctx.scope
    catalog = ctx.backends.catalog
    if "extra_devices" not in await catalog.capabilities(scope):
        return False
    tariffs = await catalog.tariffs(scope, _customer_id(ctx), "extra_devices", subscription.id)
    return bool(tariffs)


async def _claim_rows(ctx: UpdateContext) -> list[list[Button]]:
    if "claim" not in await ctx.backends.catalog.capabilities(ctx.scope):
        return []
    return [[ctx.button(label("claim", ctx.texts("button_claim")), CLAIM)]]


async def _claims(message: Message, ctx: UpdateContext | None = None) -> bool:
    """Filter: a link sent while no screen awaits input, in a shop that can claim (spec 4.10).

    A link the customer writes to support, a promo code or any other awaited input is theirs.
    """
    return (
        ctx is not None
        and ctx.conversation.expecting is None
        and "claim" in await ctx.backends.catalog.capabilities(ctx.scope)
    )


async def _claim_screen(ctx: UpdateContext, key: str) -> None:
    text = card("link_heading", ctx.texts("button_claim"), ctx.texts(key))
    await ctx.show(text, [nav_row(ctx, SECTION, show_list=True)])


def _name(ctx: UpdateContext, subscription: Subscription) -> str:
    """The subscription's own name; without one «Подписка #N» (owner, row 3.3)."""
    return subscription.name or ctx.texts("subscription_number", n=subscription.seq)


def _names(ctx: UpdateContext, subscriptions: list[Subscription]) -> dict[str, str]:
    """Names for the list, with «#N» added when names repeat."""
    names = {sub.id: _name(ctx, sub) for sub in subscriptions}
    values = list(names.values())
    return {
        sub.id: names[sub.id] if values.count(names[sub.id]) == 1 else f"{names[sub.id]} #{sub.seq}"
        for sub in subscriptions
    }


def _title(ctx: UpdateContext, subscription: Subscription) -> str:
    return subscription.tariff_title or ctx.texts("subscription_number", n=subscription.seq)


def _back_from_link(action: Action) -> str:
    """Where the link reset returns: the screen its button was on, the card or the devices."""
    return DEVICES if action.data.get("back") == DEVICES else CARD


def _device_name(device: Device) -> str:
    return device.model or device.platform or device.hwid


def _traffic(ctx: UpdateContext, value: int | None) -> str:
    """«5,0 ГиБ» as the current bot writes traffic; unknown: «недоступен»."""
    if value is None or value < 0:
        return ctx.texts("traffic_unknown")
    if value < 1024:
        return f"{value} Б"
    number = float(value)
    for unit in ("КиБ", "МиБ", "ГиБ", "ТиБ", "ПиБ"):
        number /= 1024
        if number < 1024 or unit == "ПиБ":
            return f"{number:.1f}".replace(".", ",") + f" {unit}"
    raise AssertionError("unreachable")


def _observed(ctx: UpdateContext, extras: SubscriptionExtras) -> str:
    if extras.observed_at is None:
        return ctx.texts("panel_observed_unknown")
    return ctx.texts("panel_observed", observed_at=moment(ctx, extras.observed_at))


def _hwids(action: Action) -> list[str]:
    value: Any = action.data.get("hwids")
    if not isinstance(value, list) or not all(isinstance(h, str) for h in value):
        raise NotFound()
    return value


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _plain(text: str) -> str:
    """An HTML text of the catalog as a refusal message (the error screen escapes it)."""
    return html.unescape(_TAG.sub("", text))


def _qr_png(url: str) -> bytes:
    import qrcode  # imported on use: only this screen draws images

    buffer = BytesIO()
    qrcode.make(url).save(buffer, format="PNG")
    return buffer.getvalue()
