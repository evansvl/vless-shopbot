"""`Customers` of standalone: `v5_accounts` by Telegram id (plan 3.3; spec 8.3, 8.6).

A customer is an engine account; its id is the account id and its referral code is that id too,
so `/start ref_<id>` is the link the engine already gives out (`referral_attribution`). The first
update creates the account under the engine's advisory lock on the Telegram id; later updates
refresh the username and lift a Telegram block of notifications, as the old bot did. First name,
language and the receipt email have no column in `v5_accounts` (gap for stage 6) and live in
`v5_settings["bot-user:<id>"]`.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import select, text

from vless_shopbot_core.errors import InvalidInput
from vless_shopbot_core.models import Customer, LegalSet, ShopScope, TgUser
from vless_shopbot_infrastructure.db import (
    Account,
    Job,
    Notification,
    NotificationDelivery,
    Setting,
    uid,
)
from vless_shopbot_infrastructure.referral_attribution import assign_new_referrer

from .common import Store

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from .legal import StandaloneLegal

__all__ = ["StandaloneCustomers", "profile_key"]

_USERNAME = re.compile(r"[A-Za-z0-9_]{5,32}")
_EMAIL = re.compile(r"[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}")
OUTBOX_KIND, OUTBOX_SENDING = "outbox_message", "sending"
"""`v5_jobs` rows of the outbox (row 2.4) that are being sent to Telegram right now."""
TRIAL_MARKERS = ("trial:", "trial-used:", "promo_trial:")


def profile_key(account_id: int) -> str:
    return f"bot-user:{account_id}"


class StandaloneCustomers:
    """Customers of the installation's one bot (port `Customers`)."""

    def __init__(self, store: Store, legal: StandaloneLegal):
        self.store = store
        self.legal = legal

    async def touch(self, s: ShopScope, user: TgUser, start: str | None) -> Customer:
        """Creates the customer on the first update, `ref_<code>` binds only then (spec 8.3)."""
        self.store.check(s)
        return await self.store.run(self._touch_in, user, start)

    async def accept_terms(self, s: ShopScope, customer_id: str, docs: LegalSet) -> Customer:
        """Consent with these editions; documents changed since: `Stale` (spec 8.6)."""
        self.store.check(s)

        def work(session: Session) -> Customer:
            account = self.store.account_in(session, customer_id, lock=True)
            self.legal.accept_in(session, account, docs)
            return self.customer_in(session, account)

        return await self.store.run(work)

    async def set_receipt_email(self, s: ShopScope, customer_id: str, email: str | None) -> None:
        """Receipt email; None clears it (spec 3.3 bot_users.email, 8.3)."""
        self.store.check(s)
        value = None if email is None else email.strip()
        if value is not None and (len(value) > 254 or not _EMAIL.fullmatch(value)):
            raise InvalidInput("Почта указана неверно.", code="email_invalid")

        def work(session: Session) -> None:
            account = self.store.account_in(session, customer_id, lock=True)
            self._update_profile_in(session, account, email=value)

        await self.store.run(work)

    # Helpers for the other store ports and for payments (row 2.3)

    def customer_in(self, session: Session, account: Account) -> Customer:
        """The `Customer` of an account in the caller's transaction."""
        self.legal.current_in(session)  # registers the current editions before reading consents
        terms, policy, accepted_at = self.legal.accepted_in(session, account)
        profile = self.store.setting_in(session, profile_key(account.id), {})
        return Customer(
            id=str(account.id),
            tg_user_id=account.telegram_id,
            ref_code=str(account.id),
            started_at=account.created_at,
            username=account.telegram_username,
            first_name=profile.get("first_name"),
            language_code=profile.get("language_code"),
            email=profile.get("email"),
            referred_by_id=str(account.referrer_id) if account.referrer_id else None,
            terms_accepted_at=accepted_at,
            accepted_terms=terms,
            accepted_policy=policy,
            trial_used_at=self.trial_used_at_in(session, account),
            banned_at=self.store.banned_at_in(session, account),
        )

    def trial_used_at_in(self, session: Session, account: Account) -> datetime | None:
        """When the trial was taken: the engine's markers; an old marker without a time counts
        from the account's start."""
        for prefix in TRIAL_MARKERS:
            row = session.get(Setting, prefix + str(account.id))
            if row is not None:
                at = row.value.get("granted_at") if isinstance(row.value, dict) else None
                return datetime.fromisoformat(at) if at else account.created_at
        return None

    # Internals

    def _touch_in(self, session: Session, user: TgUser, start: str | None) -> Customer:
        if not 0 < user.id < 2**63:
            raise InvalidInput("Не удалось подтвердить Telegram.", code="identity_invalid")
        # The engine's lock on the Telegram id: two first updates create one account.
        session.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": user.id})
        account = session.scalar(
            select(Account).where(Account.telegram_id == user.id).with_for_update()
        )
        if account is None:
            account = Account(telegram_id=user.id, created_at=self.store.now())
            session.add(account)
            code = start if start and start.startswith("ref_") else None
            assign_new_referrer(session, account, code, allow_legacy_alias=True)
            session.flush()
        else:
            self._resume_notifications_in(session, account)
        username = user.username if user.username and _USERNAME.fullmatch(user.username) else None
        if account.telegram_username != username:
            account.telegram_username = username
        self._update_profile_in(
            session, account, first_name=user.first_name, language_code=user.language_code
        )
        return self.customer_in(session, account)

    @staticmethod
    def _resume_notifications_in(session: Session, account: Account) -> None:
        """A fresh update from the person lifts the Telegram block of notifications.

        As `NotificationService.resume_telegram`: a new `telegram-activity:<id>` generation
        fences off a 403 of a delivery that was in flight before this update (an old
        notification or an outbox message being sent, row 2.4), so the outbox cannot block
        again what this update unblocked. The caller holds the account lock.
        """
        in_flight = session.scalar(
            select(NotificationDelivery.id)
            .join(Notification, Notification.id == NotificationDelivery.notification_id)
            .where(
                Notification.account_id == account.id,
                NotificationDelivery.channel == "telegram",
                NotificationDelivery.state == "in_flight",
            )
            .limit(1)
        )
        sending = session.scalar(
            select(Job.id)
            .where(
                Job.kind == OUTBOX_KIND,
                Job.state == OUTBOX_SENDING,
                Job.account_id == account.id,
            )
            .limit(1)
        )
        if not account.telegram_notifications_blocked and in_flight is None and sending is None:
            return
        account.telegram_notifications_blocked = False
        key = "telegram-activity:" + str(account.id)
        marker = session.get(Setting, key)
        if marker is None:
            marker = Setting(key=key)
            session.add(marker)
        marker.value = {"generation": uid()}

    def _update_profile_in(self, session: Session, account: Account, **values: object) -> None:
        key = profile_key(account.id)
        current = dict(self.store.setting_in(session, key, {}))
        wanted = {**current, **{k: v for k, v in values.items()}}
        wanted = {k: v for k, v in wanted.items() if v is not None}
        if wanted != current:
            self.store.put_setting_in(session, key, wanted)
