"""Версии документов и доказательства явного согласия общего аккаунта."""

import hashlib
import json
from html import escape
from urllib.parse import urlsplit

from markupsafe import Markup
from sqlalchemy import func, select
from vless_shopbot_core.content import validate_content
from vless_shopbot_core.errors import DomainError

from .db import Account, Audit, LegalConsent, Setting

LEGAL_LOCK = 617045502


def unconfigured_documents():
    return [{"document_type": kind, "version": "", "url": ""} for kind in ("offer", "privacy")]


def validate_legal_contents(contents):
    if not isinstance(contents, dict) or set(contents) != {"offer", "privacy"}:
        raise DomainError("legal_contents_invalid", "Укажите содержимое обоих документов.", 400)
    try:
        if len(json.dumps(contents, ensure_ascii=False)) > 1_000_000:
            raise ValueError
        for document in ("offer", "privacy"):
            nodes = contents[document]
            validate_content(nodes)
            if not nodes:
                raise ValueError
    except (ValueError, TypeError):
        raise DomainError(
            "legal_contents_invalid",
            "Документ пустой или содержит неподдерживаемое форматирование.",
            400,
        ) from None
    return {key: contents[key] for key in ("offer", "privacy")}


def placeholder_legal_configuration(base_url):
    """Очевидные черновые макеты для первичного заполнения из админки."""
    base_url = base_url.rstrip("/")
    documents = [
        {
            "document_type": "offer",
            "version": "DRAFT-placeholder-1",
            "url": base_url + "/legal/offer",
        },
        {
            "document_type": "privacy",
            "version": "DRAFT-placeholder-1",
            "url": base_url + "/legal/privacy",
        },
    ]
    contents = {
        "offer": [
            {
                "type": "heading",
                "level": 1,
                "children": [{"type": "text", "text": "ТЕСТОВАЯ ЗАГЛУШКА — заменить до публикации"}],
            },
            {
                "type": "paragraph",
                "children": [
                    {
                        "type": "bold",
                        "children": [
                            {
                                "type": "text",
                                "text": "Это демонстрационный макет, а не пользовательское соглашение.",
                            }
                        ],
                    },
                    {
                        "type": "text",
                        "text": " Он не устанавливает договорных условий. Замените весь текст и номер версии на утверждённый документ перед публичным использованием сервиса.",
                    },
                ],
            },
            {
                "type": "heading",
                "level": 2,
                "children": [{"type": "text", "text": "Сведения для заполнения"}],
            },
            {
                "type": "list",
                "ordered": False,
                "items": [
                    [{"type": "text", "text": "Наименование и реквизиты исполнителя"}],
                    [{"type": "text", "text": "Описание услуги и порядок предоставления доступа"}],
                    [{"type": "text", "text": "Стоимость, способы оплаты и правила возврата"}],
                    [{"type": "text", "text": "Срок действия и порядок изменения условий"}],
                    [{"type": "text", "text": "Контакты для обращений и претензий"}],
                ],
            },
        ],
        "privacy": [
            {
                "type": "heading",
                "level": 1,
                "children": [{"type": "text", "text": "ТЕСТОВАЯ ЗАГЛУШКА — заменить до публикации"}],
            },
            {
                "type": "paragraph",
                "children": [
                    {
                        "type": "bold",
                        "children": [
                            {
                                "type": "text",
                                "text": "Это демонстрационный макет, а не политика конфиденциальности.",
                            }
                        ],
                    },
                    {
                        "type": "text",
                        "text": " Он не описывает фактическую обработку персональных данных и не предназначен для публичного использования. Замените весь текст и номер версии на утверждённый документ.",
                    },
                ],
            },
            {
                "type": "heading",
                "level": 2,
                "children": [{"type": "text", "text": "Сведения для заполнения"}],
            },
            {
                "type": "list",
                "ordered": False,
                "items": [
                    [{"type": "text", "text": "Оператор и его контактные данные"}],
                    [{"type": "text", "text": "Какие данные собираются и из каких источников"}],
                    [{"type": "text", "text": "Цели, основания и сроки обработки"}],
                    [{"type": "text", "text": "Получатели данных, меры защиты и права пользователей"}],
                    [{"type": "text", "text": "Порядок отзыва согласия и направления запросов"}],
                ],
            },
        ],
    }
    return documents, contents


def render_legal_html(nodes):
    """Render only validated rich-text nodes; no source HTML is trusted."""
    validate_content(nodes)

    def render(items):
        output = []
        for node in items:
            kind = node["type"]
            if kind == "text":
                output.append(escape(node["text"]).replace("\n", "<br>"))
            elif kind == "emoji":
                output.append(escape(node["fallback"]))
            elif kind == "br":
                output.append("<br>")
            elif kind in {"bold", "italic", "underline", "code", "quote", "paragraph"}:
                tag = {
                    "bold": "strong",
                    "italic": "em",
                    "underline": "u",
                    "code": "code",
                    "quote": "blockquote",
                    "paragraph": "p",
                }[kind]
                output.append(f"<{tag}>{render(node['children'])}</{tag}>")
            elif kind == "heading":
                level = node.get("level", 3)
                output.append(f"<h{level}>{render(node['children'])}</h{level}>")
            elif kind == "link":
                output.append(
                    f'<a href="{escape(node["href"], quote=True)}" rel="noopener noreferrer">{render(node["children"])}</a>'
                )
            elif kind == "list":
                tag = "ol" if node.get("ordered") else "ul"
                output.append(
                    f"<{tag}>"
                    + "".join("<li>" + render(item) + "</li>" for item in node["items"])
                    + f"</{tag}>"
                )
            elif kind == "table":
                output.append(
                    '<div class="legal-table-scroll"><table><tbody>'
                    + "".join(
                        "<tr>" + "".join("<td>" + render(cell) + "</td>" for cell in row) + "</tr>"
                        for row in node["rows"]
                    )
                    + "</tbody></table></div>"
                )
            elif kind == "details":
                output.append(
                    f"<details><summary>{escape(node['title'])}</summary>{render(node['children'])}</details>"
                )
        return "".join(output)

    return Markup(render(nodes))


def validate_documents(documents):
    if not isinstance(documents, list) or len(documents) != 2:
        raise DomainError("legal_documents_invalid", "Укажите обе версии юридических документов.", 400)
    result = []
    for document in documents:
        if not isinstance(document, dict) or set(document) != {"document_type", "version", "url"}:
            raise DomainError("legal_documents_invalid", "Проверьте реквизиты документов.", 400)
        kind, version, url = (document[k] for k in ("document_type", "version", "url"))
        if not all(isinstance(v, str) for v in (kind, version, url)):
            raise DomainError("legal_documents_invalid", "Проверьте реквизиты документов.", 400)
        if any(ord(char) < 32 or ord(char) == 127 for char in version + url):
            raise DomainError("legal_documents_invalid", "Проверьте реквизиты документов.", 400)
        parsed = urlsplit(url)
        if (
            not version.strip()
            or len(version) > 100
            or len(url) > 2048
            or parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.fragment
        ):
            raise DomainError(
                "legal_documents_invalid", "Нужны явная версия и HTTPS-ссылка без учётных данных.", 400
            )
        result.append(document.copy())
    if {d["document_type"] for d in result} != {"offer", "privacy"}:
        raise DomainError(
            "legal_documents_invalid",
            "Укажите пользовательское соглашение и политику конфиденциальности.",
            400,
        )
    return sorted(result, key=lambda d: d["document_type"])


class Legal:
    def __init__(self, commerce):
        self.commerce, self.db = commerce, commerce.db

    def _stored(self, session):
        row = session.get(Setting, "legal", populate_existing=True)
        value = row.value if row and isinstance(row.value, dict) else {}
        documents = value.get("documents", [])
        contents = value.get("contents", {})
        if not isinstance(contents, dict):
            contents = {}
        normalized = {kind: [] for kind in ("offer", "privacy")}
        for kind in normalized:
            try:
                candidate = contents.get(kind, [])
                validate_content(candidate)
                normalized[kind] = candidate
            except (ValueError, TypeError):
                normalized[kind] = []
        return documents, normalized

    def current(self, session):
        raw_documents, contents = self._stored(session)
        try:
            documents = validate_documents(raw_documents)
            configured = True
        except (DomainError, ValueError):
            documents, configured = unconfigured_documents(), False
        fingerprint = {
            "documents": documents,
            "contents": {
                key: hashlib.sha256(
                    json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
                ).hexdigest()
                for key, value in contents.items()
            },
        }
        revision = hashlib.sha256(json.dumps(fingerprint, sort_keys=True).encode()).hexdigest()[:24]
        return {
            "configured": configured,
            "documents": documents,
            "revision": revision,
            "draft": configured and any(item["version"].startswith("DRAFT-") for item in documents),
        }

    def editor(self):
        with self.db.transaction() as session:
            state = self.current(session)
            _, contents = self._stored(session)
            return state | {"contents": contents}

    def document(self, kind):
        if kind not in {"offer", "privacy"}:
            raise DomainError("legal_document_missing", "Документ не найден.", 404)
        with self.db.transaction() as session:
            state = self.current(session)
            _, contents = self._stored(session)
            document = (
                next((item for item in state["documents"] if item["document_type"] == kind), None)
                if state["configured"]
                else None
            )
            return state, document, contents.get(kind, [])

    def public(self):
        with self.db.transaction() as s:
            return self.current(s)

    def configure(
        self,
        actor,
        documents,
        reason,
        *,
        contents=None,
        only_if_missing=False,
        partial=False,
        expected_revision=None,
    ):
        if not partial:
            documents = validate_documents(documents)
        elif (
            not isinstance(documents, list)
            or len(documents) != 1
            or not isinstance(documents[0], dict)
            or documents[0].get("document_type") not in {"offer", "privacy"}
        ):
            raise DomainError("legal_documents_invalid", "Выберите один юридический документ.", 400)
        if not isinstance(reason, str) or not 5 <= len(reason.strip()) <= 500:
            raise DomainError("reason_required", "Укажите причину изменения.", 400)
        with self.db.transaction() as s:
            s.execute(select(func.pg_advisory_xact_lock(LEGAL_LOCK)))
            before = self.current(s)
            old_documents, old_contents = self._stored(s)
            if contents is not None:
                if partial:
                    if (
                        not isinstance(contents, dict)
                        or len(contents) != 1
                        or next(iter(contents), None) not in {"offer", "privacy"}
                    ):
                        raise DomainError("legal_contents_invalid", "Проверьте содержимое документа.", 400)
                    old_contents.update(contents)
                    contents = old_contents
                contents = validate_legal_contents(contents)
            else:
                contents = old_contents
            if expected_revision is not None and expected_revision != before["revision"]:
                raise DomainError(
                    "legal_versions_stale",
                    "Документы обновились. Загрузите текущие версии перед сохранением.",
                    409,
                )
            if partial:
                kind = documents[0]["document_type"]
                documents = validate_documents(
                    [d for d in before["documents"] if d["document_type"] != kind] + documents
                )
            previous_by_kind = {
                item["document_type"]: item for item in old_documents if isinstance(item, dict)
            }
            next_by_kind = {item["document_type"]: item for item in documents}
            for kind in ("offer", "privacy"):
                if (
                    old_contents.get(kind) != contents.get(kind)
                    and kind in previous_by_kind
                    and previous_by_kind[kind].get("version") == next_by_kind.get(kind, {}).get("version")
                ):
                    raise DomainError(
                        "legal_version_required",
                        "При изменении текста документа увеличьте его версию.",
                        409,
                    )
            row = s.get(Setting, "legal")
            if row and only_if_missing:
                return before
            if row:
                row.value = {"documents": documents, "contents": contents}
            else:
                s.add(Setting(key="legal", value={"documents": documents, "contents": contents}))
            s.flush()
            after = self.current(s)
            before_audit = before | {
                "content_sha256": {
                    key: hashlib.sha256(
                        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
                    ).hexdigest()
                    for key, value in old_contents.items()
                }
            }
            after_audit = after | {
                "content_sha256": {
                    key: hashlib.sha256(
                        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
                    ).hexdigest()
                    for key, value in contents.items()
                }
            }
            s.add(
                Audit(
                    actor_id=actor,
                    action="legal_documents_update",
                    target="legal",
                    reason=reason,
                    details={"before": before_audit, "after": after_audit},
                )
            )
            return after

    def missing(self, page=1, page_size=25):
        if page < 1 or not 1 <= page_size <= 200:
            raise DomainError("page_invalid", "Проверьте страницу.", 400)
        with self.db.transaction() as s:
            current = self.current(s)
            checks = []
            for d in current["documents"]:
                checks.append(
                    select(LegalConsent.id)
                    .where(
                        LegalConsent.account_id == Account.id,
                        LegalConsent.document_type == d["document_type"],
                        LegalConsent.document_version == d["version"],
                        LegalConsent.document_url == d["url"],
                    )
                    .exists()
                )
            query = select(Account).where(~(checks[0] & checks[1]))
            total = s.scalar(select(func.count()).select_from(query.subquery()))
            accounts = s.scalars(query.order_by(Account.id).offset((page - 1) * page_size).limit(page_size))
            return {
                "items": [
                    {
                        "id": str(a.id),
                        "email": a.email,
                        "telegram_id": str(a.telegram_id) if a.telegram_id else None,
                        "missing": self.status_in(s, a)["missing"],
                        "legacy_evidence": a.legacy_consent,
                    }
                    for a in accounts
                ],
                "total": total,
                "page": page,
                "page_size": page_size,
            }

    def status_in(self, s, account):
        current = self.current(s)
        rows = list(
            s.scalars(
                select(LegalConsent)
                .where(LegalConsent.account_id == account.id)
                .order_by(LegalConsent.accepted_at, LegalConsent.id)
            )
        )
        accepted = {(r.document_type, r.document_version, r.document_url) for r in rows}
        missing = [
            d["document_type"]
            for d in current["documents"]
            if (d["document_type"], d["version"], d["url"]) not in accepted
        ]
        return current | {
            "accepted": current["configured"] and not missing,
            "missing": missing,
            "history": [
                {
                    "id": r.id,
                    "user_id": str(r.account_id),
                    "original_user_id": str(r.original_account_id),
                    "document_type": r.document_type,
                    "version": r.document_version,
                    "url": r.document_url,
                    "accepted_at": r.accepted_at.isoformat(),
                    "source": r.source,
                    "context": r.context,
                }
                for r in rows
            ],
            "legacy_evidence": account.legacy_consent,
        }

    def status(self, account_id):
        with self.db.transaction() as s:
            return self.status_in(s, self.commerce._account(s, account_id))

    def require_current(self, s, account):
        s.execute(select(func.pg_advisory_xact_lock(LEGAL_LOCK)))
        state = self.status_in(s, account)
        if not state["configured"]:
            raise DomainError(
                "legal_not_configured",
                "Документы сервиса ожидают подтверждения. Новые покупки временно недоступны.",
                503,
            )
        if not state["accepted"]:
            raise DomainError(
                "legal_consent_required",
                "Ознакомьтесь с текущими документами и подтвердите согласие.",
                409,
                next_action="legal",
            )

    def accept(self, account_id, documents, source, context):
        with self.db.transaction() as s:
            account = self.commerce._account(s, account_id, True)
            return self.accept_in(s, account, documents, source, context)

    def accept_in(self, s, account, documents, source, context):
        """Записывает согласие в транзакции вызывающего действия, включая вход."""
        if source not in {"website", "telegram"} or context not in {"registration", "checkout", "first_use"}:
            raise DomainError("legal_context_invalid", "Проверьте действие подтверждения.", 400)
        supplied = validate_documents(documents)
        s.execute(select(func.pg_advisory_xact_lock(LEGAL_LOCK)))
        state = self.status_in(s, account)
        if not state["configured"]:
            raise DomainError("legal_not_configured", "Версии документов ещё не подтверждены.", 503)
        if supplied != state["documents"]:
            raise DomainError(
                "legal_versions_stale",
                "Документы обновились. Прочитайте текущие версии.",
                409,
                next_action="legal",
            )
        for document in supplied:
            if document["document_type"] in state["missing"]:
                s.add(
                    LegalConsent(
                        account_id=account.id,
                        original_account_id=account.id,
                        document_type=document["document_type"],
                        document_version=document["version"],
                        document_url=document["url"],
                        source=source,
                        context=context,
                    )
                )
        s.flush()
        return self.status_in(s, account)
