"""The engine facades the Telegram admin and the cabinet use: `BotAdmin` (staff roles,
broadcasts, campaigns, messages, owner-only actions) and the Telegram unlink of `AccountsFeatures`
(row 3.8).

Moved from tests/port_reference/test_v11_bot_features.py (ported from shipap
tests/bot/test_v11_bot_features.py at cbcea3b): these five call `BotAdmin`, `Accounts` and
`Campaigns` directly and need no old bot. The unlink test is the old bot's /unlink test without
its adapter: the engine code stays with a test (plan 10.16, Q6). `account_features_context` is the private copy of
shipap tests/integration/test_v11_account_features.py::account_features_context on top of
`engine_fixtures.isolated_database`.
"""

from __future__ import annotations

from datetime import timedelta

import fakeredis
import pytest
from engine_fixtures import SYNTHETIC_DATABASE_URL, SyntheticSettings, isolated_database
from sqlalchemy import select

from vless_shopbot_core.errors import DomainError
from vless_shopbot_infrastructure.accounts import Accounts
from vless_shopbot_infrastructure.admin import Admin
from vless_shopbot_infrastructure.bot_admin import BotAdmin
from vless_shopbot_infrastructure.commerce import Commerce
from vless_shopbot_infrastructure.db import Account, Session, Subscription, now
from vless_shopbot_infrastructure.security import RateGuard, digest

CURRENT, OTHER, FOREIGN = (digest(value) for value in ("current-v11", "other-v11", "foreign-v11"))
TG, OWNER_TG = 70000000000000002, 70000000000000003


@pytest.fixture
def account_features_context(tmp_path):
    """Private copy of shipap tests/integration/test_v11_account_features.py::account_features_context."""
    from vless_shopbot_infrastructure.account_features import AccountsFeatures

    with isolated_database(tmp_path) as db:
        config = SyntheticSettings(
            _env_file=None,
            database_url=SYNTHETIC_DATABASE_URL,
            secret_key="v11-isolated-account-secret-" * 3,
            local_test=True,
            email_allowlist=["old@account.test", "new@account.test", "owner@account.test"],
            admin_email_allowlist=["owner@account.test"],
            owner_id=str(OWNER_TG),
            owner_email="owner@account.test",
            mail_dir=str(tmp_path),
        )
        accounts = Accounts(db, RateGuard(fakeredis.FakeRedis()), config)
        with db.transaction() as tx:
            tx.add_all(
                [
                    Account(
                        id=101,
                        email="old@account.test",
                        email_verified=True,
                        telegram_id=TG,
                        credit_balance="9.50",
                        credit_currency="RUB",
                    ),
                    Account(
                        id=102,
                        email="owner@account.test",
                        email_verified=True,
                        telegram_id=OWNER_TG,
                    ),
                    Account(id=103, telegram_id=70000000000000004),
                ]
            )
            tx.flush()
            tx.add_all(
                [
                    Session(
                        id=CURRENT,
                        account_id=101,
                        csrf="current-csrf",
                        auth_method="email_otp",
                        ip_address="127.0.0.1",
                        expires_at=now() + timedelta(days=1),
                        email_confirmed_at=now(),
                    ),
                    Session(
                        id=OTHER,
                        account_id=101,
                        csrf="other-csrf",
                        auth_method="telegram_oidc",
                        expires_at=now() + timedelta(days=1),
                    ),
                    Session(
                        id=FOREIGN,
                        account_id=102,
                        csrf="foreign-csrf",
                        auth_method="email_otp",
                        ip_address="127.0.0.1",
                        expires_at=now() + timedelta(days=1),
                        email_confirmed_at=now(),
                    ),
                    Subscription(
                        devices_limit=4,
                        id="v11-paid-sub",
                        account_id=101,
                        expires_at=now() + timedelta(days=30),
                    ),
                ]
            )
        yield db, accounts, AccountsFeatures(accounts), tmp_path


def test_v11_bot_broadcast_delegates_to_common_consent_and_durable_delivery(
    account_features_context,
):
    from vless_shopbot_infrastructure.db import Job

    db, accounts, _, _ = account_features_context
    accounts.settings.admin_email_allowlist.append("old@account.test")
    accounts.settings.admin_telegram_allowlist.append(str(TG))
    accounts.settings.test_telegram_recipients = str(TG)
    commerce = Commerce(db)
    commerce.accounts = accounts
    documents = [
        {"document_type": kind, "version": "v11", "url": "https://bot.example.test/" + kind}
        for kind in ("offer", "privacy")
    ]
    commerce.legal.configure(None, documents, "Синтетические документы")
    commerce.accept_legal(101, documents, "telegram", "first_use")
    facade = BotAdmin(Admin(commerce, accounts.guard, accounts), accounts.settings)
    nodes = [{"type": "text", "text": "Разрешённая рассылка"}]
    preview = facade.bot_broadcast_preview(101, nodes)
    assert preview["recipient_count"] == 1 and preview["eligible_total"] == 1
    job = facade.bot_broadcast_create(101, nodes, "Проверка общей рассылки", confirmed=True)
    assert job["delivery"] == "durable_notifications" and job["state"] == "draft"
    with db.transaction() as tx:
        assert tx.get(Job, job["id"]).payload["account_ids"] == ["101"]


def test_v11_bot_dangerous_change_does_not_depend_on_web_totp_freshness(
    account_features_context, monkeypatch
):
    import pyotp

    from vless_shopbot_infrastructure.db import AdminAuthenticator, Product

    db, accounts, _, _ = account_features_context
    moment = now()
    monkeypatch.setattr("vless_shopbot_infrastructure.admin_mfa.now", lambda: moment)
    seed = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
    accounts.settings.admin_totp_secrets = {"owner@account.test": seed}
    accounts.admin_mfa.verify(102, FOREIGN, pyotp.TOTP(seed).at(moment), "127.0.0.1")
    commerce = Commerce(db)
    commerce.accounts = accounts
    facade = BotAdmin(Admin(commerce, accounts.guard, accounts), accounts.settings)
    facade.bot_product_save(
        102,
        "standard",
        {"name": "Подтверждённое изменение"},
        "Проверена свежая MFA",
        confirmed=True,
    )
    with db.transaction() as tx:
        assert tx.get(Product, "standard").name == "Подтверждённое изменение"
        tx.get(AdminAuthenticator, 102).trust_verified_at = moment - timedelta(minutes=6)
    facade.bot_product_save(
        102,
        "standard",
        {"name": "Bot edit without fresh web TOTP"},
        "Bot configuration edit",
        confirmed=True,
    )
    with db.transaction() as tx:
        assert tx.get(Product, "standard").name == "Bot edit without fresh web TOTP"


def test_v11_bot_campaign_uses_real_web_visits_without_changing_telegram_first_touch(
    account_features_context,
):
    from vless_shopbot_infrastructure.campaigns import Campaigns

    db, accounts, _, _ = account_features_context
    accounts.settings.admin_email_allowlist.append("old@account.test")
    accounts.settings.admin_telegram_allowlist.append(str(TG))
    accounts.settings.bot_url = "https://t.me/SyntheticTestBot"
    accounts.settings.landing_url = "https://landing.example.test"
    commerce = Commerce(db)
    commerce.accounts = accounts
    facade = BotAdmin(Admin(commerce, accounts.guard, accounts), accounts.settings)
    campaign = facade.bot_utm_create(
        101,
        {"name": "Своя кампания", "source": "synthetic", "medium": "post", "campaign": "v11"},
        "Проверка веб-переходов",
        confirmed=True,
    )
    assert facade.bot_utm_list(101)["items"][0]["website_url"].startswith(
        "https://landing.example.test/?utm_id="
    )
    visits = Campaigns(commerce, accounts.settings)
    visits.visit(campaign["id"], "synthetic-browser-visitor")
    visits.visit(campaign["id"], "synthetic-browser-visitor")
    facade.record_utm_start(101, campaign["start_code"])
    statistics = facade.bot_utm_stats(101, campaign["id"])
    assert statistics["website_visits"] == 2 and statistics["website_unique_visitors"] == 1
    assert statistics["starts"] == 1 and statistics["unique_users"] == 1
    assert statistics["attribution_model"] == "canonical_account_first_touch"


def test_v11_bot_message_allows_admin_but_gift_and_backups_remain_owner_only(
    account_features_context,
):
    from vless_shopbot_infrastructure.db import Notification

    db, accounts, _, _ = account_features_context
    accounts.settings.admin_email_allowlist.append("old@account.test")
    accounts.settings.admin_telegram_allowlist.append(str(TG))
    commerce = Commerce(db)
    commerce.accounts = accounts
    facade = BotAdmin(Admin(commerce, accounts.guard, accounts), accounts.settings)
    nodes = [
        {"type": "emoji", "id": "123456789012345678", "fallback": "☀️", "label": "Солнце"},
        {"type": "text", "text": " Сообщение поддержки"},
    ]
    result = facade.bot_message(
        101, 103, nodes, "v11-message", "Обращение пользователя", confirmed=True
    )
    assert result["state"] == "queued"
    with db.transaction() as tx:
        assert tx.get(Notification, result["notification_id"]).nodes == nodes
    with pytest.raises(DomainError) as failure:
        facade.bot_grant(
            101, 103, "standard", 7, "v11-gift", "Недопустимый подарок", confirmed=True
        )
    assert failure.value.code == "staff_permission_denied"
    with pytest.raises(DomainError) as failure:
        facade.bot_backups(101)
    assert failure.value.code == "staff_permission_denied"
    assert facade.bot_backups(102)["schedule"] == "16:00"


def test_v11_bot_ordinary_admin_cannot_invoke_owner_mutations_and_owner_needs_no_web_mfa(
    account_features_context,
):
    db, accounts, _, _ = account_features_context
    accounts.settings.admin_email_allowlist.append("old@account.test")
    accounts.settings.admin_telegram_allowlist.append(str(TG))
    commerce = Commerce(db)
    commerce.accounts = accounts
    facade = BotAdmin(Admin(commerce, accounts.guard, accounts), accounts.settings)
    assert facade.bot_users_search(101, "old@account.test")["total"] == 1
    with pytest.raises(DomainError) as failure:
        facade.bot_settings(101)
    assert failure.value.code == "staff_permission_denied"
    with pytest.raises(DomainError) as failure:
        facade.bot_product_save(
            101, "standard", {"name": "Запрещено"}, "Проверка запрета", confirmed=True
        )
    assert failure.value.code == "staff_permission_denied"
    facade.bot_product_save(
        102, "standard", {"name": "Bot edit"}, "Bot configuration edit", confirmed=True
    )


def test_unlink_needs_the_linked_sender_and_never_recreates_the_account(account_features_context):
    """From `test_v11_bot_unlink_requires_explicit_actual_sender_confirmation_and_never_recreates_
    account`: only the Telegram account that is linked confirms; a repeat is a no-op; the account,
    its web session and its paid subscription stay, no account is created."""
    db, _, features, _ = account_features_context
    proof = features.request_unlink(101, CURRENT, "127.0.0.1")["proof"]
    for sender, bad in ((TG + 1, proof), (TG, "not-a-proof"), (TG, proof + "x")):
        with pytest.raises(DomainError) as failure:
            features.confirm_unlink(sender, bad)
        assert failure.value.code == "identity_proof_invalid"
    with db.transaction() as tx:
        assert tx.get(Account, 101).telegram_id == TG
        assert len(list(tx.scalars(select(Account)))) == 3
    features.confirm_unlink(TG, proof)
    assert features.confirm_unlink(TG, proof)["stage"] == "completed"
    with db.transaction() as tx:
        assert tx.get(Account, 101).telegram_id is None
        assert tx.get(Session, CURRENT) is not None
        assert tx.get(Subscription, "v11-paid-sub").account_id == 101
        assert len(list(tx.scalars(select(Account)))) == 3
    with pytest.raises(DomainError):
        features.request_unlink(101, CURRENT, "127.0.0.1")  # nothing is linked any more
