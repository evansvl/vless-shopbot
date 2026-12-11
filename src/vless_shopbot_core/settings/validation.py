"""Pydantic errors as `FieldError`, and applying a form patch to saved settings (plan 5.2, 5.6).

Checks that need the network (`getMe`, the panel, provider keys) live in standalone and return
`FieldError` in the same shape.
"""

from __future__ import annotations

import copy
from collections.abc import Collection, Iterable, Mapping
from typing import Any, get_args

from pydantic import BaseModel, SecretStr, ValidationError
from pydantic_core.core_schema import ErrorType

from ..errors import SettingsInvalid
from ..models import FieldError, LoadedSettings
from .meta import Leaf, leaf_map
from .schema import SCHEMA_VERSION, ShopSettings

# Messages for pydantic's own error types; our validators bring their own messages.
_MESSAGES: dict[str, str] = {
    "missing": "Заполните поле.",
    "extra_forbidden": "Такой настройки нет.",
    "bool_type": "Нужно «да» или «нет».",
    "bool_parsing": "Нужно «да» или «нет».",
    "int_type": "Нужно целое число.",
    "int_parsing": "Нужно целое число.",
    "int_from_float": "Нужно целое число.",
    "decimal_type": "Нужно число, например 10 или 2,5.",
    "decimal_parsing": "Нужно число, например 10 или 2,5.",
    "finite_number": "Нужно обычное число.",
    "string_type": "Нужен текст.",
    "string_too_short": "Заполните поле.",
    "string_too_long": "Слишком длинно.",
    "literal_error": "Выберите значение из списка.",
    "uuid_type": "Нужен UUID вида 3f2b1c4d-1234-4abc-9def-0123456789ab.",
    "uuid_parsing": "Нужен UUID вида 3f2b1c4d-1234-4abc-9def-0123456789ab.",
    "list_type": "Нужен список.",
    "dict_type": "Неверный формат.",
    "model_type": "Неверный формат.",
    "model_attributes_type": "Неверный формат.",
    "frozen_instance": "Поле нельзя изменить.",
    "too_short": "Добавьте хотя бы одно значение.",
    "too_long": "Слишком много значений.",
}
_FALLBACK = "Неверное значение."
_BUILTIN = frozenset(get_args(ErrorType))


def _path(loc: Iterable[str | int], field: object) -> str:
    parts = [str(part) for part in loc if not str(part).startswith("[")]  # drop '[key]' markers
    if isinstance(field, str) and field:
        parts.append(field)
    return ".".join(parts)


def _converted(error: Mapping[str, Any], prefix: str = "") -> FieldError:
    code = error["type"]
    context = error.get("ctx") or {}
    if code in _MESSAGES:
        message = _MESSAGES[code]
    elif code in _BUILTIN:
        message = _FALLBACK  # pydantic's English text is never shown
    else:
        message = error["msg"]  # PydanticCustomError from our validators: already Russian
    path = _path((*filter(None, prefix.split(".")), *error["loc"]), context.get("field"))
    return FieldError(path, code, message)


def _raw_errors(exc: ValidationError) -> list[Any]:
    return exc.errors(include_input=False, include_url=False)


def field_errors(exc: ValidationError, prefix: str = "") -> tuple[FieldError, ...]:
    """One `FieldError` per pydantic error, with a Russian message and without the input value."""
    return tuple(dict.fromkeys(_converted(error, prefix) for error in _raw_errors(exc)))


# Stored settings

_PASSES = 10  # cross-field rules run only after field errors are gone, so fixing takes passes


def _reset_path(error: Mapping[str, Any], known: Mapping[str, Leaf], groups: set[str]) -> str:
    """What `load_stored` drops to fix the error: a leaf, a map key, a group or a flag."""
    loc = [str(part) for part in error["loc"] if not str(part).startswith("[")]
    reset = (error.get("ctx") or {}).get("reset")
    if isinstance(reset, str):
        return ".".join([*loc, reset])
    for size in range(len(loc), 0, -1):
        path = ".".join(loc[:size])
        leaf = known.get(path)
        if leaf is not None:
            if leaf.widget == "map" and size < len(loc):
                return ".".join(loc[: size + 1])  # one bad key, the other keys stay
            return path
        if path in groups:
            return path if size == len(loc) else ".".join(loc[: size + 1])
    return ".".join(loc[:1])


def _drop(data: dict[str, Any], path: str) -> None:
    *parents, last = path.split(".")
    node: Any = data
    for part in parents:
        node = node.get(part) if isinstance(node, dict) else None
    if isinstance(node, dict):
        node.pop(last, None)


def load_stored(raw: Mapping[str, Any]) -> LoadedSettings:
    """Settings from a stored dict; each invalid value falls back to its default with a warning.

    Storage is not changed: the owner sees the warnings and fixes the fields. A cross-field rule
    turns the dependent flag off (`channel.required`, `payments.stars_enabled`, withdrawal).
    A stored `version` other than the current one is reported; values are still read field by
    field, as there are no schema migrations yet.
    """
    # Deep copy: dropping invalid nested values must never touch the caller's stored dict.
    data = nest(copy.deepcopy(dict(raw))) if isinstance(raw, Mapping) else {}
    warnings: list[FieldError] = []
    version = data.pop("version", SCHEMA_VERSION)
    if version != SCHEMA_VERSION:
        warnings.append(
            FieldError("version", "version_unknown", "Настройки другой версии. Проверьте их.")
        )
    known = leaf_map(ShopSettings)
    groups = {path.rsplit(".", 1)[0] for path in known if "." in path}
    groups |= {".".join(path.split(".")[:n]) for path in groups for n in range(1, path.count("."))}
    for _ in range(_PASSES):
        try:
            settings = ShopSettings.model_validate(data)
        except ValidationError as exc:
            for error in _raw_errors(exc):
                warning = _converted(error)
                if error["type"] == "extra_forbidden":
                    warning = FieldError(
                        warning.path, "unknown", "Настройка больше не используется."
                    )
                warnings.append(warning)
                _drop(data, _reset_path(error, known, groups))
            continue
        return LoadedSettings(settings, tuple(dict.fromkeys(warnings)))
    warnings.append(FieldError("", "reset", "Настройки не прочитаны, действуют стандартные."))
    return LoadedSettings(ShopSettings(), tuple(dict.fromkeys(warnings)))


# Patches


def _dump(model: type[BaseModel], current: BaseModel | Mapping[str, Any] | None) -> dict[str, Any]:
    """Nested python values with secrets revealed, so they validate again unchanged."""
    if isinstance(current, BaseModel):
        return current.model_dump()
    return merge(model().model_dump(), nest(current or {}))


def nest(values: Mapping[str, Any]) -> dict[str, Any]:
    """{'a.b': 1} becomes {'a': {'b': 1}}; nested mappings are kept as they are."""
    result: dict[str, Any] = {}
    for key, value in values.items():
        node = result
        *parents, last = str(key).split(".")
        for part in parents:
            node = node.setdefault(part, {})
        if isinstance(value, Mapping) and isinstance(node.get(last), dict):
            node[last] = merge(node[last], value)
        else:
            node[last] = dict(value) if isinstance(value, Mapping) else value
    return result


def merge(base: dict[str, Any], update: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for key, value in update.items():
        if isinstance(value, Mapping) and isinstance(result.get(key), dict):
            result[key] = merge(result[key], value)
        else:
            result[key] = value
    return result


def _is_blank(value: object) -> bool:
    if isinstance(value, SecretStr):
        value = value.get_secret_value()
    return value is None or (isinstance(value, str) and not value.strip())


def apply_patch[M: BaseModel](
    model: type[M],
    current: M | Mapping[str, Any] | None,
    patch: Mapping[str, Any],
    *,
    locked: Collection[str] = (),
) -> M:
    """Saved settings with a form patch applied, or `SettingsInvalid` with errors by field.

    `patch` maps dotted leaf paths to new values. An empty secret keeps the saved one, as before.
    A path in `locked` is set in env: it is shown in the form but not changed here.
    """
    known = leaf_map(model)
    data = _dump(model, current)
    errors: list[FieldError] = []
    for path, value in patch.items():
        leaf = known.get(path)
        if leaf is None:
            errors.append(FieldError(path, "unknown", "Такой настройки нет."))
            continue
        if path in locked:
            errors.append(FieldError(path, "locked", "Задано в .env, здесь не меняется."))
            continue
        if leaf.ui.readonly:
            errors.append(FieldError(path, "readonly", "Это поле не меняется."))
            continue
        if leaf.secret and _is_blank(value):
            continue
        node = data
        *parents, last = path.split(".")
        for part in parents:
            node = node[part]
        node[last] = value
    try:
        result = model.model_validate(data)
    except ValidationError as exc:
        errors.extend(field_errors(exc))
        result = None
    if errors:
        raise SettingsInvalid(tuple(dict.fromkeys(errors)))
    assert result is not None
    return result
