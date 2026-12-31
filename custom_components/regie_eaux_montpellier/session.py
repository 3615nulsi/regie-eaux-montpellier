"""Private, per-contract session handoff between HA setup and reauthentication."""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256

from aiohttp import CookieJar

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .api import PortalSession
from .const import DOMAIN


class SessionCache:
    """Never write the emailed code, partial session or unbounded token to disk."""

    def __init__(self, hass: HomeAssistant, key: str, username: str) -> None:
        self._memory = hass.data.setdefault(f"{DOMAIN}.sessions", {})
        self._key = key
        self._account = sha256(username.encode()).hexdigest()
        self.cookies = CookieJar(quote_cookie=False)
        self._store = Store(hass, 1, f"{DOMAIN}.session.{key}", private=True, atomic_writes=True)

    async def load(self) -> PortalSession:
        cached = self._memory.get(self._key)
        if cached and cached[0] == self._account:
            self.cookies = cached[2]
            return replace(cached[1])
        data = await self._store.async_load()
        if isinstance(data, dict) and data.get("account") == self._account:
            return PortalSession(requires_mfa=data.get("requires_mfa") is True)
        return PortalSession()

    async def save(self, session: PortalSession) -> None:
        """Save a copy so a flow cannot mutate the running coordinator."""
        self._memory[self._key] = (self._account, replace(session), self.cookies)
        if session.requires_mfa:
            await self._store.async_save({"account": self._account, "requires_mfa": True})
        else:
            await self._store.async_remove()

    async def remove(self) -> None:
        self._memory.pop(self._key, None)
        await self._store.async_remove()
