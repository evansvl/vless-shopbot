"""Fake remote services for the standalone ports (plan 7.1).

- `RemoteServer` (from `tests/conftest.py`) is the fake Remnawave panel; its `handle` serves
  an `httpx.MockTransport`, which the harness passes as `ctx.panel_transport`.
- `ProviderServer` stands for the payment providers' HTTP APIs: it records every request and
  answers through `respond`, which the payments hooks set; until then it answers 503.
- Signed provider webhooks are built with `helpers.signed_payment`.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx
from conftest import RemoteServer
from helpers import signed_payment

__all__ = ["ProviderCall", "ProviderServer", "RemoteServer", "signed_payment"]


@dataclass(frozen=True)
class ProviderCall:
    """One request a provider client sent."""

    method: str
    host: str
    path: str
    body: object


@dataclass(eq=False)
class ProviderServer:
    """Fake HTTP side of every payment provider of one shop."""

    calls: list[ProviderCall] = field(default_factory=list)
    respond: Callable[[httpx.Request], httpx.Response] | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        content = request.content
        try:
            body: object = json.loads(content) if content else None
        except ValueError:
            body = content.decode(errors="replace")
        self.calls.append(ProviderCall(request.method, request.url.host, request.url.path, body))
        if self.respond is None:
            return httpx.Response(503, json={"message": "no fake provider response configured"})
        return self.respond(request)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)
