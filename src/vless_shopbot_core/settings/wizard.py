"""Steps of the standalone setup wizard as data (plan 5.3).

The wizard opens on `/setup` while required fields are empty. Each step is saved at once, so the
wizard can be left and resumed. Fields of a step come from the `step` hint of the schema; paths are
those of `StandaloneSettings` (`install.*`, `shop.*`). Steps 5 and 6 have no settings fields:
the first tariff is shop data, and the launch step shows a summary.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, SecretStr

from .meta import leaves
from .schema import StandaloneSettings
from .validation import merge, nest

StepKind = Literal["fields", "tariff", "launch"]


@dataclass(frozen=True)
class WizardStep:
    id: str
    number: int
    title: str
    kind: StepKind
    fields: tuple[str, ...] = ()
    # Network check standalone runs before going on: telegram (getMe), panel, merchant keys.
    check: Literal["telegram", "panel", "merchant"] | None = None
    help: str = ""


_STEPS: tuple[tuple[str, str, StepKind, str | None, str], ...] = (
    ("telegram", "Бот в Telegram", "fields", "telegram", ""),
    ("panel", "Панель Remnawave", "fields", "panel", ""),
    ("payments", "Оплата", "fields", "merchant", "Включите хотя бы один способ оплаты."),
    (
        "shop",
        "Магазин",
        "fields",
        None,
        "Пользовательское соглашение и политика собираются из общих шаблонов с данными бота.",
    ),
    ("tariff", "Первый тариф", "tariff", None, "Название, цена, срок и число устройств."),
    ("launch", "Запуск", "launch", None, "Проверьте итог и запустите бота."),
)


def _steps() -> tuple[WizardStep, ...]:
    fields: dict[str, list[str]] = {}
    for leaf in leaves(StandaloneSettings):
        if leaf.ui.step is not None:
            fields.setdefault(leaf.ui.step, []).append(leaf.path)
    unknown = set(fields) - {step_id for step_id, *_ in _STEPS}
    if unknown:
        raise RuntimeError(f"schema names unknown wizard steps: {sorted(unknown)}")
    return tuple(
        WizardStep(step_id, number, title, kind, tuple(fields.get(step_id, ())), check, help_)
        for number, (step_id, title, kind, check, help_) in enumerate(_STEPS, start=1)
    )


WIZARD_STEPS: tuple[WizardStep, ...] = _steps()


def _blank(value: Any) -> bool:
    if isinstance(value, SecretStr):
        value = value.get_secret_value()
    return value in (None, "", [], {})


def missing_required(
    values: StandaloneSettings | Mapping[str, Any] | None,
    model: type[BaseModel] = StandaloneSettings,
) -> tuple[str, ...]:
    """Paths of required fields that are still empty, in schema order; empty means ready.

    Standalone passes values with env overrides applied: a token set in env is not missing.
    """
    if isinstance(values, BaseModel):
        data = values.model_dump()
    else:
        data = merge(model().model_dump(), nest(values or {}))
    missing = []
    for leaf in leaves(model):
        if not leaf.ui.required:
            continue
        node: Any = data
        for part in leaf.path.split("."):
            node = node.get(part) if isinstance(node, Mapping) else None
        if _blank(node):
            missing.append(leaf.path)
    return tuple(missing)


def first_open_step(values: StandaloneSettings | Mapping[str, Any] | None) -> WizardStep | None:
    """The step the wizard opens on: the first one with an empty required field."""
    missing = set(missing_required(values))
    return next((step for step in WIZARD_STEPS if missing & set(step.fields)), None)
