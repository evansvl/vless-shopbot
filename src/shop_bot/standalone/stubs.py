"""Placeholder ports for standalone modules that are not written yet."""

from __future__ import annotations

import inspect
from typing import Any

__all__ = ["NotYetImplemented", "is_stub", "stub"]


class NotYetImplemented(NotImplementedError):
    """The standalone module that implements this port does not exist yet.

    Contract runners report it as skipped, like `contracts.NotApplicable`.
    """


def stub(port: type, module: str, row: str) -> Any:
    """An object with every method of `port` and its exact parameters; each call raises.

    `Backends` checks method names and parameters, so the stub passes its check, and the
    error says which module and plan row will provide the port.
    """
    message = f"standalone {port.__name__} is not implemented yet: {module} (plan row {row})"
    namespace: dict[str, Any] = {"__repr__": lambda self: f"<stub {port.__name__}>"}
    for name, member in vars(port).items():
        if name.startswith("_") or not callable(member):
            continue
        namespace[name] = _method(member, message)
    cls = type(f"Stub{port.__name__}", (), namespace)
    cls._standalone_stub = True  # type: ignore[attr-defined]
    return cls()


def is_stub(value: object) -> bool:
    """Whether `value` is a placeholder made by `stub`."""
    return bool(getattr(type(value), "_standalone_stub", False))


def _method(member: Any, message: str) -> Any:
    if inspect.iscoroutinefunction(member):

        async def method(self, *args: Any, **kwargs: Any) -> Any:
            raise NotYetImplemented(message)

    else:

        def method(self, *args: Any, **kwargs: Any) -> Any:
            raise NotYetImplemented(message)

    method.__name__ = method.__qualname__ = member.__name__
    method.__signature__ = inspect.signature(member)  # type: ignore[attr-defined]
    return method
