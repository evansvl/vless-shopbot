"""`Legal` of standalone: the installation's own texts, numbered (plan 10.7, p. 5; spec 8.6).

Until migration `shop_0030_legal_versions` an installation works on its own texts from the editor
`/legal-documents`: `v5_settings["legal"]` holds the version string, address and content of the
agreement (`offer`, core kind `terms`) and the policy (`privacy`, core kind `policy`). The core
wants a numbered edition with a `conditions_hash`; the hash covers the version string, the address
and the text, and the number comes from `v5_settings["legal_editions"]`, which registers every
edition the first time a reader sees it. Template version is None: own texts (`LegalEdition`).

A consent row of `v6_legal_consents` names a version string and an address, as the engine
records it; the accepted edition is the newest registered edition with that pair.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import func, select

from vless_shopbot_core.errors import Stale
from vless_shopbot_core.models import LegalDocument, LegalEdition, LegalKind, LegalSet, ShopScope
from vless_shopbot_infrastructure.db import Account, LegalConsent
from vless_shopbot_infrastructure.legal import LEGAL_LOCK
from vless_shopbot_infrastructure.legal import Legal as EngineLegal

from .common import Store

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

__all__ = ["StandaloneLegal"]

REGISTRY = "legal_editions"
ENGINE_KIND: dict[LegalKind, str] = {"terms": "offer", "policy": "privacy"}
CORE_KIND = {engine: core for core, engine in ENGINE_KIND.items()}


class StandaloneLegal:
    """Current editions of the installation's documents (port `Legal`)."""

    def __init__(self, store: Store):
        self.store = store

    async def current(self, s: ShopScope) -> LegalSet | None:
        """Terms and policy when both are configured, else None: standalone then sells without
        consent and warns the owner (`storefront.NO_DOCUMENTS`)."""
        self.store.check(s)
        return await self.store.run(self.current_in)

    # Helpers for the other store ports and for payments (row 2.3)

    def current_in(self, session: Session) -> LegalSet | None:
        """The current `LegalSet` in the caller's transaction; registers a new edition."""
        engine = EngineLegal(self.store.engine)
        state = engine.current(session)
        if not state["configured"]:
            return None
        _, contents = engine._stored(session)
        documents = {item["document_type"]: item for item in state["documents"]}
        found = {
            kind: self._edition_in(session, kind, documents[ENGINE_KIND[kind]], contents)
            for kind in ("terms", "policy")
        }
        return LegalSet(terms=found["terms"], policy=found["policy"])

    def accepted_in(
        self, session: Session, account: Account
    ) -> tuple[LegalEdition | None, LegalEdition | None, datetime | None]:
        """Accepted terms, accepted policy and when the later of the two was accepted."""
        registry = self.store.setting_in(session, REGISTRY, {})
        found: dict[str, tuple[datetime, LegalEdition]] = {}
        for row in session.scalars(
            select(LegalConsent).where(LegalConsent.account_id == account.id)
        ):
            kind = CORE_KIND.get(row.document_type)
            if kind is None:
                continue
            edition = _accepted(registry, kind, row)  # type: ignore[arg-type]
            # The latest consent wins; at the same moment, the newer edition.
            candidate = (row.accepted_at, edition)
            best = found.get(kind)
            if best is None or (candidate[0], edition.version) > (best[0], best[1].version):
                found[kind] = candidate
        terms, policy = found.get("terms"), found.get("policy")
        at = max(terms[0], policy[0]) if terms and policy else None
        return (terms[1] if terms else None), (policy[1] if policy else None), at

    def accept_in(self, session: Session, account: Account, docs: LegalSet) -> None:
        """Records consent with `docs`, which must be the current editions (spec 8.6)."""
        session.execute(select(func.pg_advisory_xact_lock(LEGAL_LOCK)))
        current = self.current_in(session)
        if current is None or not _same(current, docs):
            raise Stale("Документы обновились. Прочитайте текущие версии.", code="legal_stale")
        state = EngineLegal(self.store.engine).status_in(session, account)
        for document in state["documents"]:
            if document["document_type"] in state["missing"]:
                session.add(
                    LegalConsent(
                        account_id=account.id,
                        original_account_id=account.id,
                        document_type=document["document_type"],
                        document_version=document["version"],
                        document_url=document["url"],
                        source="telegram",
                        context="first_use",
                        accepted_at=self.store.now(),
                    )
                )
        session.flush()

    # Editions

    def _edition_in(
        self, session: Session, kind: LegalKind, document: dict, contents: dict
    ) -> LegalDocument:
        text_hash = hashlib.sha256(
            json.dumps(contents.get(document["document_type"], []), sort_keys=True).encode()
        ).hexdigest()
        conditions = _conditions_hash(kind, document["version"], document["url"], text_hash)
        entry = _find(self.store.setting_in(session, REGISTRY, {}), kind, conditions)
        if entry is None:
            # The first reader of a new edition numbers it; the lock orders concurrent readers.
            session.execute(select(func.pg_advisory_xact_lock(LEGAL_LOCK)))
            registry = dict(self.store.setting_in(session, REGISTRY, {}))
            entry = _find(registry, kind, conditions)
            if entry is None:
                listed = list(registry.get(kind, []))
                entry = {
                    "number": len(listed) + 1,
                    "hash": conditions,
                    "version": document["version"],
                    "url": document["url"],
                    "effective_at": self.store.now().isoformat(),
                }
                registry[kind] = [*listed, entry]
                self.store.put_setting_in(session, REGISTRY, registry)
                session.flush()
        return LegalDocument(
            id=f"{kind}-v{entry['number']}",
            kind=kind,
            version=entry["number"],
            template_version=None,
            conditions_hash=conditions,
            url=document["url"],
            effective_at=datetime.fromisoformat(entry["effective_at"]),
        )


def _conditions_hash(kind: str, version: str, url: str, text_hash: str) -> str:
    value = json.dumps([kind, version, url, text_hash])
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def _find(registry: dict, kind: str, conditions: str) -> dict | None:
    return next((e for e in registry.get(kind, []) if e.get("hash") == conditions), None)


def _accepted(registry: dict, kind: LegalKind, row: LegalConsent) -> LegalEdition:
    """The newest registered edition with the consent's version and address."""
    matches = [
        entry
        for entry in registry.get(kind, [])
        if entry.get("version") == row.document_version and entry.get("url") == row.document_url
    ]
    if matches:
        entry = max(matches, key=lambda item: item["number"])
        return LegalEdition(
            id=f"{kind}-v{entry['number']}",
            kind=kind,
            version=entry["number"],
            template_version=None,
            conditions_hash=entry["hash"],
        )
    # Consent to an edition nobody has read through this port: it never equals a current one.
    unknown = _conditions_hash(kind, row.document_version, row.document_url, "unregistered")
    return LegalEdition(
        id=f"{kind}-v0", kind=kind, version=0, template_version=None, conditions_hash=unknown
    )


def _same(current: LegalSet, docs: LegalSet) -> bool:
    return all(
        a.conditions_hash == b.conditions_hash and a.version == b.version
        for a, b in ((current.terms, docs.terms), (current.policy, docs.policy))
    )
