"""Form description built from the settings schema (plan 5.2, 5.4, 5.5).

`describe()` is pure: Flask renders the result with a template in standalone, the vpn.supply
cabinet renders the same description from JSON. Values are JSON-friendly (`Decimal` and `UUID`
as strings). Secrets are never echoed: a secret field carries only `has_value`.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, SecretStr

from ..models import FieldError
from .meta import GROUPS, Choice, Leaf, Mode, Scope, Section, Widget, leaves
from .validation import merge, nest

__all__ = ["FormField", "FormGroup", "SettingsForm", "describe"]


@dataclass(frozen=True)
class FormField:
    path: str
    label: str
    help: str
    widget: Widget
    value: Any  # None for secrets
    has_value: bool
    secret: bool = False
    required: bool = False  # needed before the bot can sell
    readonly: bool = False
    locked_by: str | None = None  # env variable that sets the field; shown, not editable
    choices: tuple[Choice, ...] = ()
    errors: tuple[FieldError, ...] = ()


@dataclass(frozen=True)
class FormGroup:
    id: str
    title: str
    section: Section
    fields: tuple[FormField, ...]


@dataclass(frozen=True)
class SettingsForm:
    groups: tuple[FormGroup, ...]
    errors: tuple[FieldError, ...] = ()  # every error, also those of hidden fields

    def field(self, path: str) -> FormField | None:
        return next((f for g in self.groups for f in g.fields if f.path == path), None)


def _get(data: Mapping[str, Any], path: str) -> Any:
    node: Any = data
    for part in path.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return None
        node = node[part]
    return node


def _json(value: Any) -> Any:
    """Raw form input made JSON-friendly; secrets never reach here."""
    if isinstance(value, Mapping):
        return {str(key): _json(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_json(item) for item in value]
    if value is None or isinstance(value, bool | int | float | str):
        return value
    return str(value)


def _values(
    model: type[BaseModel], values: BaseModel | Mapping[str, Any] | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """(display values, raw values); raw values tell whether a secret is set."""
    if isinstance(values, BaseModel):
        return values.model_dump(mode="json"), values.model_dump()
    # Raw input that failed validation is shown back as entered (plan 5.6).
    raw = merge(model().model_dump(), nest(values or {}))
    return _json(merge(model().model_dump(mode="json"), nest(values or {}))), raw


def _has(value: Any) -> bool:
    if isinstance(value, SecretStr):
        value = value.get_secret_value()
    return value not in (None, "", [], {})


def _errors_of(path: str, errors: Iterable[FieldError]) -> tuple[FieldError, ...]:
    return tuple(e for e in errors if e.path == path or e.path.startswith(path + "."))


def _visible(
    leaf: Leaf, mode: Mode, scope: Scope | None, capabilities: Collection[str] | None
) -> bool:
    if not leaf.shown_in(mode) or (scope is not None and leaf.ui.scope != scope):
        return False
    return leaf.ui.capability is None or capabilities is None or leaf.ui.capability in capabilities


def describe(
    model: type[BaseModel],
    values: BaseModel | Mapping[str, Any] | None = None,
    *,
    mode: Mode,
    scope: Scope | None = None,
    capabilities: Collection[str] | None = None,
    locked: Mapping[str, str] | Collection[str] = (),
    errors: Iterable[FieldError] = (),
    choices: Mapping[str, Iterable[Choice]] | None = None,
) -> SettingsForm:
    """Groups and fields of `model` for `mode`, in the fixed order of `GROUPS` and field hints.

    `values` is a validated model or raw (possibly invalid) input, nested or with dotted keys.
    `scope` picks bot or team settings of the hosted cabinet: by default a hosted form shows bot
    settings only, a standalone form shows both, since one install is one bot and one owner.
    `capabilities` hides fields of features the implementation lacks; None shows every field.
    `locked` lists paths set in env, or maps them to the env variable name. `choices` adds options
    known only at runtime, such as merchant methods for `payments.methods`.
    """
    errors = tuple(errors)
    if scope is None and mode == "hosted":
        scope = "bot"
    shown, raw = _values(model, values)
    extra_choices = {path: tuple(items) for path, items in (choices or {}).items()}
    by_group: dict[str, list[tuple[int, int, FormField]]] = {}
    for index, leaf in enumerate(leaves(model)):
        if not _visible(leaf, mode, scope, capabilities):
            continue
        locked_by = None
        if leaf.path in locked:
            env = locked.get(leaf.path) if isinstance(locked, Mapping) else None
            locked_by = env or leaf.ui.env or "env"
        current = _get(raw, leaf.path)
        field = FormField(
            path=leaf.path,
            label=leaf.ui.label,
            help=leaf.ui.help,
            widget=leaf.widget,
            value=None if leaf.secret else _get(shown, leaf.path),
            has_value=_has(current),
            secret=leaf.secret,
            required=leaf.ui.required,
            readonly=leaf.ui.readonly,
            locked_by=locked_by,
            choices=extra_choices.get(leaf.path, leaf.choices),
            errors=_errors_of(leaf.path, errors),
        )
        by_group.setdefault(leaf.ui.group, []).append((leaf.ui.order, index, field))
    groups = tuple(
        FormGroup(
            group.id,
            group.title,
            group.section,
            tuple(field for _, _, field in sorted(by_group[group.id], key=lambda item: item[:2])),
        )
        for group in GROUPS
        if group.id in by_group
    )
    return SettingsForm(groups, errors)
