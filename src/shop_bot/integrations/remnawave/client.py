"""Remnawave v3 API. Contract provenance and SDK evaluation: docs/ai/ARCHITECTURE.md."""

import asyncio
import logging
from datetime import timedelta
from urllib.parse import quote, urlsplit

import httpx
from pydantic import ValidationError

from shop_bot.core.time import utcnow
from shop_bot.integrations.remnawave.exceptions import RemnawaveError
from shop_bot.integrations.remnawave.models import RemoteUser, UserAccess

log = logging.getLogger(__name__)


class RemnawaveClient:
    def __init__(self, base_url: str, token: str, *, transport=None):
        parts = urlsplit(base_url)
        if (
            parts.scheme not in ("http", "https")
            or not parts.netloc
            or parts.query
            or parts.fragment
            or parts.username
            or parts.password
        ):
            raise ValueError(
                "Remnawave base URL must be an http(s) origin without credentials or query"
            )
        if not token:
            raise ValueError("Remnawave API token is required")
        self.http = httpx.AsyncClient(
            base_url=base_url.rstrip("/").removesuffix("/api") + "/api/",
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx.Timeout(15),
            transport=transport,
            follow_redirects=False,
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.http.aclose()

    async def _request(self, method, path, *, data=None, missing_ok=False):
        # Only reads retry automatically. Writes recover using durable operation state.
        attempts = 3 if method == "GET" else 1
        for attempt in range(attempts):
            try:
                response = await self.http.request(method, path, json=data)
            except httpx.RequestError:
                if attempt + 1 < attempts:
                    await asyncio.sleep(0.1 * (attempt + 1))
                    continue
                log.warning("operation=remnawave method=%s transport_failure=true", method)
                raise RemnawaveError(method) from None
            if response.status_code == 404 and missing_ok:
                return None
            if response.status_code >= 500 and attempt + 1 < attempts:
                await asyncio.sleep(0.1 * (attempt + 1))
                continue
            if not 200 <= response.status_code < 300:
                log.warning("operation=remnawave method=%s status=%s", method, response.status_code)
                raise RemnawaveError(method, response.status_code)
            if response.status_code in (202, 204):
                return None
            try:
                return response.json()["response"]
            except (ValueError, KeyError, TypeError):
                raise RemnawaveError("malformed_response") from None

    @staticmethod
    def _user(data):
        try:
            user = RemoteUser.model_validate(data)
            if user.expire_at.tzinfo is None:
                raise ValueError
            return user
        except (ValidationError, ValueError):
            raise RemnawaveError("malformed_user_response") from None

    async def get_user(self, user_id: int) -> RemoteUser:
        return self._user(await self._request("GET", f"users/{int(user_id)}"))

    async def find_user(self, username: str) -> RemoteUser | None:
        data = await self._request(
            "GET", f"users/by-username/{quote(username, safe='')}", missing_ok=True
        )
        return None if data is None else self._user(data)

    async def create_user(self, username: str, telegram_id: int, access: UserAccess) -> RemoteUser:
        data = access.model_dump(by_alias=True, mode="json")
        data.update(username=username, telegramId=telegram_id, trafficLimitStrategy="NO_RESET")
        return self._user(await self._request("POST", "users", data=data))

    async def update_user(self, user_id: int, access: UserAccess) -> RemoteUser:
        data = access.model_dump(by_alias=True, mode="json")
        data["id"] = int(user_id)
        return self._user(await self._request("PATCH", "users", data=data))

    async def set_enabled(self, user_id: int, enabled: bool) -> RemoteUser:
        action = "enable" if enabled else "disable"
        return self._user(await self._request("POST", f"users/{int(user_id)}/actions/{action}"))

    async def extend_expiration(self, user_id: int, days: int) -> RemoteUser:
        if days <= 0:
            raise ValueError("days must be positive")
        user = await self.get_user(user_id)
        target = max(utcnow(), user.expire_at) + timedelta(days=days)
        return self._user(
            await self._request(
                "PATCH",
                "users",
                data={"id": user_id, "expireAt": target.isoformat(), "status": "ACTIVE"},
            )
        )

    async def update_limits(self, user_id: int, *, traffic: int, devices: int):
        if traffic < 0 or devices < 0:
            raise ValueError("limits cannot be negative")
        return self._user(
            await self._request(
                "PATCH",
                "users",
                data={"id": user_id, "trafficLimitBytes": traffic, "hwidDeviceLimit": devices},
            )
        )

    async def assign_squads(self, user_id: int, squads: list[str]):
        return self._user(
            await self._request(
                "PATCH", "users", data={"id": user_id, "activeInternalSquads": squads}
            )
        )

    async def subscription_url(self, user_id: int) -> str:
        return str((await self.get_user(user_id)).subscription_url)

    async def delete_user(self, user_id: int):
        await self._request("DELETE", f"users/{int(user_id)}")

    async def squads(self) -> list[dict]:
        data = await self._request("GET", "internal-squads")
        if not isinstance(data, dict) or not isinstance(data.get("internalSquads"), list):
            raise RemnawaveError("malformed_squads_response")
        return data["internalSquads"]
