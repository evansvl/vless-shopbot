"""Help, profile and bonuses of the customer bot (plan row 3.6, spec 8.3).

Screens:

- «FAQ» (`help`, `/help`): links to the bot's documents, the support row of row 3.6a
  (`support.contact_rows`), then the topics the bot has (`faq` with `topic`): «Промокоды и
  скидки» with the `promos` capability, «Реферальная программа» with the referral program on,
  «О проекте» and «Поддержка» when their texts are not empty. Topics of the old site (purchase on
  the site, recurring payments, one-click payment) have no counterpart in the core and are left out.
- «О проекте»: the shop's text, its channel and documents: agreement, policy and refunds (spec 8.3).
- «Профиль» (`profile`): account, receipt email, bonus balance with the `bonuses` capability and
  money spent in this bot, rubles and stars apart (spec 8.3).
- «Бонусы» (`bonuses`, with `bonuses` or `referrals`): bonus balance with `bonuses` and the code
  waiting for the next payment.
  The referral screen is row 3.11: buttons here lead to its `referral` action.

The menu entries «Профиль», «Бонусы» and «FAQ» are added to `ScreenDeps.menu` in `register`.
"""

from __future__ import annotations

from decimal import Decimal

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from ..errors import NotFound
from ..models import Button, Customer, ProfileStats, Promo
from ..texts import Html, html_escape
from . import Action, OnAction, ScreenDeps, UpdateContext, support
from .menu import BONUSES, HELP, PROFILE, MenuEntry, MenuFacts
from .ui import ICONS, card, label, nav_row, plural

__all__ = [
    "EXTRA_ICONS",
    "REFERRAL",
    "capabilities",
    "icon_label",
    "percent_text",
    "promo_reward",
    "register",
    "rub",
    "section",
]

REFERRAL = "referral"
"""Menu action of the referral screen (row 3.11)."""
SUBSCRIPTIONS = "subscriptions"
"""Menu action of the subscription list (row 3.3)."""

EXTRA_ICONS = {
    "subscription": "🎫",
    "promo_continue": "▶️",
    "promo_claim": "🎟",
    "profile_id": "🆔",
    "profile_email": "✉️",
    "profile_bonus": "💎",
    "promo_code": "🔖",
    "promo_reward": "🎁",
}
"""Emoji of today's theme (`sunrise_bot.theme.ICONS`) that `ui.ICONS` does not have yet."""

_BONUS_SECTION = frozenset({"bonuses", "referrals"})
"""Capabilities that give the «Бонусы» section something to show (as row 3.2 decides)."""

# FAQ topics in button order: the label text key and the icon of the button.
_TOPICS = {
    "promos": ("faq_promos_title", "promo"),
    "referrals": ("faq_referrals_title", "referral"),
    "about": ("button_about", "help"),
    "support": ("button_support", "help"),
}


# Formatting shared with `promo`


def icon_label(key: str, text: str) -> str:
    """A button label with the emoji of `key` from `ui.ICONS` or `EXTRA_ICONS`."""
    emoji = EXTRA_ICONS.get(key)
    return f"{emoji} {text}" if emoji else label(key, text)


def section(icon: str, title: str, value: object) -> str:
    """`🆔 <b>Аккаунт: </b>value`; `title` is rendered HTML, `value` is escaped unless `Html`."""
    shown = value if isinstance(value, Html) else html_escape(value)
    return f"{EXTRA_ICONS.get(icon) or ICONS[icon]} <b>{title}: </b>{shown}"


def rub(kop: int) -> str:
    """`1 234,50 ₽` from kopecks, as today's bot shows money."""
    whole, cents = divmod(abs(kop), 100)
    sign = "-" if kop < 0 else ""
    return f"{sign}{whole:,}".replace(",", " ") + f",{cents:02d} ₽"


def percent_text(value: Decimal | int) -> str:
    """`10` or `2,5`: a percent without trailing zeros."""
    return format(Decimal(str(value)).normalize(), "f").replace(".", ",")


def promo_reward(ctx: UpdateContext, promo: Promo) -> str:
    """What the code gives: «Скидка 10%», «Скидка 100,00 ₽», «Бесплатный доступ: 7 дней»."""
    if promo.reward_type == "percent":
        return ctx.texts("promo_reward_percent", percent=percent_text(promo.percent or 0))
    if promo.reward_type == "fixed":
        return ctx.texts("promo_reward_fixed", amount=rub(promo.amount_kop or 0))
    days = promo.reward_days or 0
    return ctx.texts("promo_reward_days", days=f"{days} {plural(days, ('день', 'дня', 'дней'))}")


async def capabilities(ctx: UpdateContext) -> frozenset[str]:
    """What this shop's implementation can do (plan 3.2)."""
    return await ctx.backends.catalog.capabilities(ctx.scope)


def referrals_on(ctx: UpdateContext, caps: frozenset[str]) -> bool:
    """The referral program exists and the owner has it switched on (spec 4.14)."""
    return (
        "referrals" in caps
        and ctx.backends.referrals is not None
        and ctx.settings.referrals.enabled
    )


def _customer(ctx: UpdateContext) -> Customer:
    if ctx.customer is None:
        raise NotFound()
    return ctx.customer


# Main menu


def _profile_entry(ctx: UpdateContext, facts: MenuFacts) -> Button:
    return ctx.button(label("profile", ctx.texts("button_profile")), "profile")


def _bonuses_entry(ctx: UpdateContext, facts: MenuFacts) -> Button | None:
    if not _BONUS_SECTION & facts.capabilities:
        return None
    return ctx.button(label("bonuses", ctx.texts("button_bonuses")), "bonuses")


def _help_entry(ctx: UpdateContext, facts: MenuFacts) -> Button:
    return ctx.button(label("help", ctx.texts("button_faq")), "help")


# Screens


async def help_screen(ctx: UpdateContext) -> tuple[str, list[list[Button]]]:
    """FAQ: documents, the support row and the topics the bot has."""
    texts = ctx.texts
    rows: list[list[Button]] = []
    docs = await ctx.backends.legal.current(ctx.scope)
    if docs is not None:
        rows.append([ctx.link_button(label("terms", texts("button_terms")), docs.terms.url)])
        rows.append([ctx.link_button(label("policy", texts("button_policy")), docs.policy.url)])
    rows += support.contact_rows(ctx)
    for topic in await faq_topics(ctx):
        key, icon = _TOPICS[topic]
        rows.append([ctx.button(label(icon, texts(key)), "faq", topic=topic)])
    rows.append(nav_row(ctx))
    return card("help_heading", texts("faq_title"), texts("faq_intro")), rows


async def faq_topics(ctx: UpdateContext) -> list[str]:
    """Topics of this bot in button order: only what the bot can do and has a text for."""
    caps = await capabilities(ctx)
    topics = []
    if "promos" in caps and ctx.backends.promos is not None:
        topics.append("promos")
    if referrals_on(ctx, caps):
        topics.append("referrals")
    if ctx.texts("about").strip():
        topics.append("about")
    if ctx.texts("support_text").strip():
        topics.append("support")
    return topics


async def topic_screen(ctx: UpdateContext, topic: str) -> tuple[str, list[list[Button]]]:
    """One FAQ topic; a topic the bot does not have any more is `NotFound`."""
    if topic not in await faq_topics(ctx):
        raise NotFound()
    texts = ctx.texts
    rows: list[list[Button]] = []
    if topic == "promos":
        title = texts("faq_promos_title")
        body = texts("faq_promos", period_discounts=await _period_discounts(ctx))
        rows.append([ctx.button(label("promo", texts("button_activate_promo")), "promo")])
    elif topic == "referrals":
        title = texts("faq_referrals_title")
        body = texts("faq_referrals", referral_terms=_referral_terms(ctx))
        rows.append([ctx.button(label("referral", texts("button_my_invites")), REFERRAL)])
    elif topic == "about":
        title, body = texts("about_title"), texts("about").strip()
        rows += await _about_links(ctx)
    else:
        title, body = texts("support_title"), texts("support_text").strip()
        rows += support.contact_rows(ctx)
    rows.append(nav_row(ctx, "help"))
    return card("help_heading", title, body), rows


async def _about_links(ctx: UpdateContext) -> list[list[Button]]:
    """«О проекте»: the channel and the documents with refunds (spec 8.3)."""
    texts, rows = ctx.texts, []
    if channel := ctx.settings.channel.url:
        rows.append([ctx.link_button(label("channel", texts("button_channel_open")), channel)])
    docs = await ctx.backends.legal.current(ctx.scope)
    if docs is not None:
        rows.append([ctx.link_button(label("terms", texts("button_terms")), docs.terms.url)])
        rows.append([ctx.link_button(label("policy", texts("button_policy")), docs.policy.url)])
        rows.append([ctx.link_button(label("refund", texts("button_refund")), docs.refund_url)])
    return rows


async def _period_discounts(ctx: UpdateContext) -> Html:
    """«Скидки за срок на тариф: 3 мес.: 10%; …» when every tariff has the same discounts."""
    texts = ctx.texts
    by_months: dict[int, int] = {}
    same = True
    tariffs = await ctx.backends.catalog.tariffs(ctx.scope, _customer(ctx).id, "new", None)
    for tariff in tariffs:
        for option in tariff.options:
            known = by_months.setdefault(option.months, option.discount_percent)
            same = same and known == option.discount_percent
    items = [
        texts("faq_period_discount", n=months, percent=discount)
        for months, discount in sorted(by_months.items())
        if discount > 0
    ]
    if not same or not items:
        return Html(texts("faq_period_discounts_none"))
    return Html(texts("faq_period_discounts", discounts="; ".join(items)))


def _referral_terms(ctx: UpdateContext) -> Html:
    """The first level's percent of the referral program (spec 4.14)."""
    levels = ctx.settings.referrals.levels
    if not levels:
        return Html(ctx.texts("faq_referral_terms_none"))
    return Html(ctx.texts("faq_referral_terms", percent=percent_text(levels[0])))


async def profile_screen(ctx: UpdateContext) -> tuple[str, list[list[Button]]]:
    """Account, receipt email, bonus balance and money spent in this bot (spec 8.3)."""
    customer = _customer(ctx)
    texts = ctx.texts
    caps = await capabilities(ctx)
    email = customer.email or Html(texts("profile_email_none"))
    lines = [
        section("profile_id", texts("profile_account"), customer.id),
        section("profile_email", texts("profile_email"), email),
    ]
    if "bonuses" in caps:
        account = await ctx.backends.balance.account(ctx.scope, customer.id)
        lines.append(
            section("profile_bonus", texts("profile_bonus"), rub(account.bonus_balance_kop))
        )
    stats = await ctx.backends.subscriptions.profile(ctx.scope, customer.id)
    lines.append(section("history", texts("profile_spent"), _spent(stats)))
    rows: list[list[Button]] = []
    if referrals_on(ctx, caps):
        rows.append([ctx.button(label("referral", texts("button_referral")), REFERRAL)])
    devices = label("subscriptions", texts("button_devices"))
    rows.append([ctx.button(devices, SUBSCRIPTIONS)])
    rows.append(nav_row(ctx))
    return card("profile_heading", texts("profile_title"), "\n".join(lines)), rows


def _spent(stats: ProfileStats) -> str:
    """Rubles, and stars apart when there are any: `1 234,00 ₽, 50 звёзд`."""
    spent = rub(stats.spent_kop)
    if stats.spent_stars:
        n = stats.spent_stars
        spent += f", {n} {plural(n, ('звезда', 'звезды', 'звёзд'))}"
    return spent


async def bonuses_screen(ctx: UpdateContext) -> tuple[str, list[list[Button]]]:
    """Bonus balance and the code waiting for the next payment; referral parts are row 3.11."""
    customer = _customer(ctx)
    caps = await capabilities(ctx)
    if not _BONUS_SECTION & caps:
        raise NotFound()
    texts = ctx.texts
    lines = []
    if "bonuses" in caps:
        account = await ctx.backends.balance.account(ctx.scope, customer.id)
        lines.append(texts("bonuses_balance", amount=rub(account.bonus_balance_kop)))
    promos = ctx.backends.promos
    if promos is not None and "promos" in caps:
        active = await promos.active(ctx.scope, customer.id)
        if active is not None:
            lines.append(texts("bonuses_promo", code=active.code, reward=promo_reward(ctx, active)))
    body = "\n\n".join(filter(None, ["\n".join(lines), texts("bonuses_guide")]))
    rows: list[list[Button]] = []
    if referrals_on(ctx, caps):
        rows.append([ctx.button(label("referral", texts("button_referral")), REFERRAL)])
    rows.append(nav_row(ctx))
    return card("bonuses_heading", texts("bonuses_title"), body), rows


# Handlers


def register(router: Router, deps: ScreenDeps) -> None:
    """FAQ and its topics, profile and bonuses, and their main menu entries."""
    deps.menu.add(MenuEntry("profile", PROFILE, _profile_entry))
    deps.menu.add(MenuEntry("bonuses", BONUSES, _bonuses_entry))
    deps.menu.add(MenuEntry("help", HELP, _help_entry))
    screens = Router(name="info")

    @screens.message(Command("help"))
    async def help_command(message: Message, ctx: UpdateContext) -> None:
        await ctx.send(*await help_screen(ctx))

    @screens.callback_query(OnAction("help"))
    async def help_button(query: CallbackQuery, ctx: UpdateContext) -> None:
        await ctx.show(*await help_screen(ctx))

    @screens.callback_query(OnAction("faq"))
    async def topic(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        await ctx.show(*await topic_screen(ctx, str(action.data.get("topic", ""))))

    @screens.callback_query(OnAction("profile"))
    async def profile(query: CallbackQuery, ctx: UpdateContext) -> None:
        await ctx.show(*await profile_screen(ctx))

    @screens.callback_query(OnAction("bonuses"))
    async def bonuses(query: CallbackQuery, ctx: UpdateContext) -> None:
        await ctx.show(*await bonuses_screen(ctx))

    router.include_router(screens)
