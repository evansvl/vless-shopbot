"""Fakes bound to one shop: the standalone settings editor and the operations queue."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

from ...errors import DomainError
from ...operations import (
    KINDS,
    OperationDetail,
    OperationFilter,
    OperationsPage,
    Resolution,
    ResolutionEntry,
    paginate,
)
from ...settings import SettingsForm, ShopSettings, apply_patch, describe
from .state import Base, ShopState, store_saved


class MemorySettingsEditor:
    """`SettingsEditor` of one shop; a failed save writes nothing (plan 5.2, 5.6)."""

    def __init__(self, platform: Base, shop: ShopState):
        self._platform, self._shop = platform, shop

    async def form(self) -> SettingsForm:
        """The standalone settings screen built from the saved values (plan 5.4)."""
        return describe(
            ShopSettings,
            self._shop.settings,
            mode="standalone",
            capabilities=self._platform._capabilities,
        )

    async def save(self, patch: Mapping[str, object], actor: str) -> ShopSettings:
        """Applies the patch or raises `SettingsInvalid` (plan 5.6)."""
        saved = apply_patch(ShopSettings, self._shop.settings, patch)
        store_saved(self._shop, saved, patch)
        return saved


class MemoryOperationsQueue:
    """`OperationsQueue` of one shop; resolved records leave the queue (plan 3.5)."""

    def __init__(self, platform: Base, shop: ShopState):
        self._platform, self._shop = platform, shop

    def _open(self):
        return [r for r in self._shop.operations.values() if not r.resolved]

    def list(self, filter: OperationFilter) -> OperationsPage:
        records = self._open()
        page, cursor = paginate(records, filter)
        counts = {kind: sum(r.kind == kind for r in records) for kind in KINDS}
        return OperationsPage(
            records=page, counts=counts, checked_at=self._platform.now(), next_cursor=cursor
        )

    def get(self, kind: str, id: str) -> OperationDetail | None:
        record = self._shop.operations.get((kind, id))
        if record is None:
            return None
        journal = tuple(e for e in self._shop.resolutions if (e.kind, e.id) == (kind, id))
        return OperationDetail(record=record, checked_at=self._platform.now(), journal=journal)

    def resolve(self, resolution: Resolution) -> ResolutionEntry:
        """Closes the record or raises `operation_review_stale` and writes nothing."""
        key = (resolution.kind, resolution.id)
        record = self._shop.operations.get(key)
        if record is None:
            raise DomainError("not_found", "Запись не найдена.", 404, next_action="back")
        if record.resolved or not record.can_resolve or record.token != resolution.token:
            raise DomainError(
                "operation_review_stale",
                "Запись изменилась. Обновите очередь и проверьте её заново.",
                409,
            )
        entry = ResolutionEntry(
            actor=str(resolution.actor),
            actor_label=str(resolution.actor),
            at=self._platform.now(),
            comment=resolution.comment,
            kind=resolution.kind,
            id=resolution.id,
        )
        self._shop.operations[key] = replace(record, resolved=True)
        self._shop.resolutions.append(entry)
        return entry
