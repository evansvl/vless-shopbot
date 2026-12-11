"""Bot documents: the user agreement (`terms`) and the privacy policy (`policy`) from shared
templates with the bot data (spec 8.6, plan 1.6 and 10.7).

Refunds are a section of the agreement with the `refund` anchor; there is no separate document.
Templates live one file per version in `templates/<kind>/v<N>.md.j2`; a released file is never
edited, and every version has a release date in `TEMPLATE_DATES`.

    data = LegalData.build(...)            # or LegalData.from_mapping(json)
    doc = render("terms", data)            # latest template version
    doc.data_hash, doc.conditions_hash     # stored with the edition in legal_documents
    to_html(doc, Page(edition=1, published=date.today(), address=url))
    to_text(doc)
"""

from .data import (
    PAYMENT_METHODS,
    WITHDRAWAL_METHODS,
    Features,
    Labels,
    LegalData,
    LegalDataError,
    Referral,
    WithdrawalLine,
    button_label,
    format_percent,
    withdrawal_details,
    withdrawal_lines,
)
from .render import (
    KINDS,
    TEMPLATE_DATES,
    TITLES,
    Document,
    LegalTemplateError,
    Page,
    Point,
    Section,
    latest_version,
    parse_markup,
    periods_text,
    render,
    render_markup,
    to_html,
    to_text,
    version_date,
    versions,
)

__all__ = [
    "KINDS",
    "PAYMENT_METHODS",
    "TEMPLATE_DATES",
    "TITLES",
    "WITHDRAWAL_METHODS",
    "Document",
    "Features",
    "Labels",
    "LegalData",
    "LegalDataError",
    "LegalTemplateError",
    "Page",
    "Point",
    "Referral",
    "Section",
    "WithdrawalLine",
    "button_label",
    "format_percent",
    "latest_version",
    "parse_markup",
    "periods_text",
    "render",
    "render_markup",
    "to_html",
    "to_text",
    "version_date",
    "versions",
    "withdrawal_details",
    "withdrawal_lines",
]
