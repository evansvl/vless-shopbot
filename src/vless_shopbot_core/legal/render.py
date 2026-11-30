"""Bot document rendering: Jinja template, markup, numbering, hashes, HTML and text (spec 8.6).

Pipeline: template version N with the bot data gives markup ("## Title @anchor", "- point",
"  * list line", "  + paragraph after the list"); the markup is parsed into sections and points,
and numbers are assigned on output. A template simply omits a disabled section or point, so the
numbering is always contiguous. Rendering is local, without external calls: standalone and the
platform build documents with this code.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, fields, replace
from datetime import date
from functools import cache
from importlib import resources
from typing import Literal

from jinja2 import Environment, PackageLoader, StrictUndefined, select_autoescape
from markupsafe import Markup, escape

from .data import Labels, LegalData, format_percent

Kind = Literal["terms", "policy"]
KINDS: tuple[Kind, ...] = ("terms", "policy")
TITLES: dict[str, str] = {
    "terms": "Пользовательское соглашение",
    "policy": "Политика конфиденциальности",
}
# Release date of every template version (spec 8.6, plan 10.7 item 1). A new file needs an entry.
# TODO: set to the v3.1.0 release date (owner decision 30.11.2026); 2026-12-01 is a placeholder.
TEMPLATE_DATES: dict[tuple[str, int], date] = {
    ("terms", 1): date(2026, 12, 1),
    ("policy", 1): date(2026, 12, 1),
}
_ROMAN = ("I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X")
_VERSION_FILE = re.compile(r"^v([1-9]\d*)\.md\.j2$")
_ANCHOR = re.compile(r"\s+@([a-z][a-z-]*)$")
_LEFTOVER = ("{{", "}}", "{%", "%}", "{#", "#}")
_JINJA = re.compile(r"\{\{.*?\}\}|\{%.*?%\}|\{#.*?#\}", re.S)
_URL = re.compile(r"(https://[^\s<,]+[^\s<,.;])")


class LegalTemplateError(ValueError):
    """The template gives markup the renderer does not understand: a template bug, not data."""


@dataclass(frozen=True)
class Point:
    text: str
    items: tuple[str, ...] = ()  # list lines inside the point
    after: tuple[str, ...] = ()  # paragraphs after the list


@dataclass(frozen=True)
class Section:
    title: str
    anchor: str | None
    points: tuple[Point, ...]


@dataclass(frozen=True)
class Document:
    """A rendered document of one kind. The hashes go into its edition (`legal_documents`)."""

    kind: Kind
    template_version: int
    brand: str
    sections: tuple[Section, ...]
    # Changes when the document text changes: a new edition is published (spec 8.6).
    data_hash: str
    # Changes when the terms for the user change: consent is asked again (spec 8.6).
    conditions_hash: str

    @property
    def title(self) -> str:
        return TITLES[self.kind]


@dataclass(frozen=True)
class Page:
    """Page header and footer: the bot's edition number, its date and its permanent address."""

    edition: int
    published: date
    address: str


def versions(kind: Kind) -> tuple[int, ...]:
    """Template versions of a kind from the files `templates/<kind>/v<N>.md.j2`, ascending."""
    _check_kind(kind)
    folder = resources.files(__package__).joinpath("templates", kind)
    found = (_VERSION_FILE.match(entry.name) for entry in folder.iterdir())
    return tuple(sorted(int(m[1]) for m in found if m))


def latest_version(kind: Kind) -> int:
    return versions(kind)[-1]


def version_date(kind: Kind, version: int) -> date:
    """Release date of a template version (`legal_templates`, spec 8.6)."""
    _check_kind(kind)
    if (kind, version) not in TEMPLATE_DATES:
        raise LegalTemplateError(f"Нет даты у шаблона {kind} версии {version}")
    return TEMPLATE_DATES[kind, version]


def render(kind: Kind, data: LegalData, version: int | None = None) -> Document:
    """A document of `kind` from template `version` (the latest by default) with the bot data."""
    version = latest_version(kind) if version is None else version
    markup = render_markup(kind, data, version)
    return Document(
        kind=kind,
        template_version=version,
        brand=data.brand,
        sections=parse_markup(markup),
        data_hash=_hash(kind, markup),
        conditions_hash=_hash(kind, render_markup(kind, _neutral(data), version)),
    )


def render_markup(kind: Kind, data: LegalData, version: int) -> str:
    """Document markup after Jinja, before numbering."""
    _check_kind(kind)
    if version not in versions(kind):
        raise LegalTemplateError(f"Нет шаблона {kind} версии {version}")
    name = f"{kind}/v{version}.md.j2"
    _check_source(name)
    values = {f.name: getattr(data, f.name) for f in fields(data)}
    values["periods_text"] = periods_text(data.periods_days)
    return _environment().get_template(name).render(**values)


def parse_markup(markup: str) -> tuple[Section, ...]:
    """Markup into sections and points; an unknown line is a template error.

    Substituted data may contain any characters except line breaks (`LegalData` rejects them):
    Jinja does not evaluate substituted values again, and the markup is line-based."""
    sections: list[tuple[str, str | None, list[list]]] = []
    for line in markup.splitlines():
        if not line.strip():
            continue
        if line.startswith("## "):
            title, anchor = line[3:].strip(), None
            if match := _ANCHOR.search(title):
                anchor, title = match[1], title[: match.start()]
            sections.append((title, anchor, []))
        elif line.startswith("- ") and sections:
            sections[-1][2].append([line[2:].strip(), [], []])
        elif line.startswith(("  * ", "  + ")) and sections and sections[-1][2]:
            point = sections[-1][2][-1]
            if line.startswith("  * ") and point[2]:
                raise LegalTemplateError(f"Строка списка после абзаца: {line!r}")
            point[1 if line.startswith("  * ") else 2].append(line[4:].strip())
        else:
            raise LegalTemplateError(f"Непонятная строка шаблона: {line!r}")
    anchors = [anchor for _, anchor, _ in sections if anchor]
    if len(anchors) != len(set(anchors)):
        raise LegalTemplateError("Якоря разделов повторяются")
    out = []
    for title, anchor, points in sections:
        if not points:
            raise LegalTemplateError(f"Раздел без пунктов: {title!r}")
        out.append(
            Section(title, anchor, tuple(Point(t, tuple(i), tuple(a)) for t, i, a in points))
        )
    return tuple(out)


def to_text(doc: Document) -> str:
    """Numbered text as in the owner's samples: «1. Раздел», «1.1. Пункт», list lines."""
    out = []
    for i, section in enumerate(doc.sections, 1):
        out.append(f"{i}. {section.title}")
        for j, point in enumerate(section.points, 1):
            out.append(f"{i}.{j}. {point.text}")
            out.extend(point.items + point.after)
    return "\n".join(out) + "\n"


def to_html(doc: Document, page: Page) -> str:
    """Static page: inline CSS, light and dark theme, A4 print, no JS (spec 8.6)."""
    meta = (
        f"{doc.brand} · редакция {page.edition} от {page.published:%d.%m.%Y}"
        f" · шаблон {doc.template_version}"
    )
    return (
        _environment()
        .get_template("layout.html")
        .render(
            title=doc.title,
            brand=doc.brand,
            meta=meta,
            address=page.address,
            sections=doc.sections,
        )
    )


def periods_text(days: tuple[int, ...] | list[int]) -> str:
    """Tariff periods: «1, 3, 6 или 12 месяцев»; periods not divisible by 30 are in days."""
    days = sorted(set(days))
    if all(d % 30 == 0 for d in days):
        months = [str(d // 30) for d in days]
        return f"{join_or(months)} {_plural(days[-1] // 30, ('месяц', 'месяца', 'месяцев'))}"
    return join_or(
        f"{d // 30} {_plural(d // 30, ('месяц', 'месяца', 'месяцев'))}"
        if d % 30 == 0
        else f"{d} {_plural(d, ('день', 'дня', 'дней'))}"
        for d in days
    )


def join_or(items) -> str:
    items = list(items)
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " или " + items[-1]


def hours(n: int) -> str:
    """Hours in the genitive after «в течение»: «24 часов», «21 часа»."""
    return f"{n} {'часа' if n % 10 == 1 and n % 100 != 11 else 'часов'}"


def _plural(n: int, forms: tuple[str, str, str]) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return forms[0]
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return forms[1]
    return forms[2]


def _linkify(text: str) -> Markup:
    return Markup(_URL.sub(r'<a href="\1">\1</a>', str(escape(text))))


@cache
def _environment() -> Environment:
    env = Environment(
        loader=PackageLoader(__package__, "templates"),
        undefined=StrictUndefined,
        autoescape=select_autoescape(enabled_extensions=("html",), default_for_string=False),
        keep_trailing_newline=True,
    )
    env.filters.update(
        join_or=join_or,
        join_list=lambda items: ", ".join(items),
        roman=lambda n: _ROMAN[n - 1],
        hours=hours,
        linkify=_linkify,
        percent=format_percent,
    )
    return env


def _neutral(data: LegalData) -> LegalData:
    """The data with fixed values for everything that does not change the terms (spec 8.6,
    "Consent"): brand and bot link, clients, tariff periods, payment methods, button texts.
    Missing buttons (`None`) stay missing: that is a section switched on or off."""
    labels = Labels(**{f.name: _label(data.labels, f.name) for f in fields(Labels)})
    return replace(
        data,
        brand="brand",
        bot_url="https://t.me/bot",
        clients=("client",),
        payment_methods=("payment",),
        periods_days=(30,),
        month_30_days=True,
        expiry_in_main_menu=True,
        labels=labels,
    )


def _label(labels: Labels, name: str) -> str | None:
    return None if getattr(labels, name) is None else name


@cache
def _check_source(name: str) -> None:
    """Template text outside Jinja tags must not contain Jinja delimiters: a stray `}}` or `#}`
    would otherwise reach the document."""
    source = _environment().loader.get_source(_environment(), name)[0]
    rest = _JINJA.sub("", source)
    if bad := [token for token in _LEFTOVER if token in rest]:
        raise LegalTemplateError(f"Остаток Jinja в шаблоне {name}: {' '.join(bad)}")


def _hash(kind: str, markup: str) -> str:
    lines = [line.rstrip() for line in markup.splitlines() if line.strip()]
    return hashlib.sha256("\n".join([kind, *lines]).encode("utf-8")).hexdigest()


def _check_kind(kind: str) -> None:
    if kind not in KINDS:
        raise LegalTemplateError(f"Неизвестный вид документа: {kind!r}")
