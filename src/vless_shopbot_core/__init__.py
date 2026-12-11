"""Ядро vless-shopbot: сценарии, модели и порты, общие для standalone и hosted.

Ядро не знает, в каком режиме работает: всё, что отличается, стоит за портами (`ports`),
данные между ними ходят в моделях (`models`), ошибки описаны в `errors`. Ядро не импортирует
Flask, SQLAlchemy, Redis, HTTP-клиенты и пакеты standalone (план 3.1, 5.3).
"""

# Version of the port contract (plan 9.1): the major number grows with an incompatible change
# of a port, the minor one with a compatible addition. botgate pins the exact tag.
# 2.1 (row 3.5): `JobRequest.fact` and `payer` that `Jobs` must keep, the job kind
# `stars_refund`, `Payments.claim_stars_invoice`, `release_stars_invoice` and `stars_invoice_sent`.
# 2.2 (row 3.10): `Balance.then_paid`, the order a «top up and pay» topup paid.
# 2.3 (row 3.11): `Button.copy_text`, a button that copies its text (Bot API CopyTextButton);
# `Referrals` tells the owner of a new and a cancelled request, the owner's decision tells the
# customer (`render.withdrawal_notice`), and repeating a decision changes nothing.
# 3.0 (row 3.11, incompatible): `Referrals.request_withdrawal` requires `details_seen` and
# refuses a request to details saved after the customer confirmed (payout_details_changed).
# 3.1 (row 3.8): `Subscription.retention` and `rotation`, `Payment.review`: optional, read
# fail-closed by the core; contract harness hooks `hold_states`, `hold_subscription` and
# `open_rotation` with the contracts of a held subscription and an open rotation;
# `PanelBackend.remove_devices` raises `TemporaryFailure` with the panel down and `Conflict` code
# panel_review_required with its data on review, nothing sent (hook `panel_fault`).
# A payment on review offers nothing to pay in any status (hook `review_payment`).
PORTS_VERSION = "3.1"
