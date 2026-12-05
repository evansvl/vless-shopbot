"""Повторное согласие и проверка на pre_checkout по редакциям документов (spec 8.6, «Согласие»)."""

from datetime import UTC, datetime

from vless_shopbot_core.consent import checkout_allowed, needs_consent, same_conditions
from vless_shopbot_core.models import Customer, LegalDocument, LegalEdition, LegalSet

T0 = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)


def edition(kind="terms", version=1, template=1, conditions="aa"):
    return LegalEdition(
        id=f"{kind}-{version}",
        kind=kind,
        version=version,
        template_version=template,
        conditions_hash=conditions,
    )


def current(terms=None, policy=None):
    def doc(item):
        return LegalDocument(
            **{
                f: getattr(item, f)
                for f in ("id", "kind", "version", "template_version", "conditions_hash")
            },
            url=f"https://vpn.example/legal/{item.kind}",
            effective_at=T0,
        )

    return LegalSet(terms=doc(terms or edition()), policy=doc(policy or edition("policy")))


def customer(terms=None, policy=None):
    return Customer(
        id="c1",
        tg_user_id=100000001,
        ref_code="abcd1234",
        started_at=T0,
        accepted_terms=terms,
        accepted_policy=policy,
    )


def test_nothing_accepted_needs_consent():
    assert needs_consent(customer(), current())
    assert needs_consent(customer(terms=edition()), current())


def test_new_edition_with_same_conditions_does_not_ask_again():
    # Новый бренд или тарифы: номер редакции растёт, условия те же.
    later = current(edition(version=2), edition("policy", version=3))
    assert not needs_consent(customer(edition(), edition("policy")), later)
    assert same_conditions(edition(), edition(version=2))


def test_other_conditions_or_template_ask_again():
    accepted = customer(edition(), edition("policy"))
    assert needs_consent(accepted, current(edition(version=2, conditions="bb")))
    assert needs_consent(accepted, current(policy=edition("policy", version=2, template=2)))
    assert not same_conditions(edition(), edition("policy"))


def test_own_texts_compare_by_conditions_hash():
    own = edition(template=None, conditions="own-1")
    assert not needs_consent(customer(own, edition("policy")), current(own))
    assert needs_consent(customer(own, edition("policy")), current(edition()))


def test_checkout_accepts_same_conditions_or_newer_edition():
    invoice = edition(version=2)
    assert checkout_allowed(edition(version=1), invoice)  # условия те же, редакция старше
    assert checkout_allowed(edition(version=3, conditions="bb"), invoice)  # принял новее счёта
    assert not checkout_allowed(edition(version=1, conditions="bb"), invoice)
    assert not checkout_allowed(edition(version=1, template=2), invoice)
    assert not checkout_allowed(None, invoice)
    assert not checkout_allowed(edition("policy", version=5), invoice)


def test_an_order_placed_without_documents_passes_pre_checkout():
    from vless_shopbot_core.consent import NO_DOCUMENTS, checkout_allowed

    assert checkout_allowed(None, NO_DOCUMENTS)
    other = NO_DOCUMENTS.__class__(
        id="t1", kind="terms", version=0, template_version=None, conditions_hash=""
    )
    assert not checkout_allowed(None, other), "only the exact empty edition is exempt"
