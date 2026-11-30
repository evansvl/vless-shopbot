"""Согласие с документами бота: когда снова спрашивать «Принимаю условия» (spec 8.6, «Согласие»).

Чистые функции: обе реализации отдают редакции в моделях, решение принимает ядро.
"""

from __future__ import annotations

from .models import Customer, LegalEdition, LegalSet


def same_conditions(accepted: LegalEdition, current: LegalEdition) -> bool:
    """Условия совпадают: тот же вид, та же версия шаблона и тот же `conditions_hash` (spec 8.6)."""
    return (
        accepted.kind == current.kind
        and accepted.template_version == current.template_version
        and accepted.conditions_hash == current.conditions_hash
    )


def needs_consent(customer: Customer, current: LegalSet) -> bool:
    """Нужно ли снова показать «Принимаю условия» перед пробным периодом, покупкой и продлением."""
    pairs = ((customer.accepted_terms, current.terms), (customer.accepted_policy, current.policy))
    return any(accepted is None or not same_conditions(accepted, doc) for accepted, doc in pairs)


def checkout_allowed(accepted: LegalEdition | None, invoice: LegalEdition) -> bool:
    """Проверка на `pre_checkout_query`: принятая редакция соглашения совпадает с редакцией счёта
    по условиям или новее её (spec 8.6)."""
    if accepted is None or accepted.kind != "terms" or invoice.kind != "terms":
        return False
    return same_conditions(accepted, invoice) or accepted.version > invoice.version
