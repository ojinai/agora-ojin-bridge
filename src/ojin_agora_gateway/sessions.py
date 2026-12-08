"""One-session-at-a-time registry with idle timeout (the Agora SDK allows one instance per process)."""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from .ports import SessionStarter

log = logging.getLogger("ojin_agora_gateway")


class Busy(Exception):
    pass


class UnknownSession(Exception):
    pass


@dataclass
class _Entry:
    session_id: str
    key_digest: bytes
    last_activity: float
    idle_timeout_s: float


def _digest(api_key: str) -> bytes:
    return hashlib.sha256(api_key.encode()).digest()


class SessionRegistry:
    def __init__(
        self,
        starter: SessionStarter,
        idle_timeout_s: float = 120.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._starter = starter
        self._idle = idle_timeout_s
        self._clock = clock
        self._current: _Entry | None = None
        self._starting = False

    @property
    def active_session_id(self) -> str | None:
        return self._current.session_id if self._current else None

    async def start(self, api_key: str, begin, idle_timeout_s: float | None = None) -> str:
        """`begin` is an awaitable factory that starts the session via the SessionStarter."""
        await self.expire_idle()
        if self._current is not None or self._starting:
            raise Busy
        self._starting = True
        try:
            session_id = await begin()
        finally:
            self._starting = False
        self._current = _Entry(
            session_id, _digest(api_key), self._clock(), self._idle if idle_timeout_s is None else idle_timeout_s
        )
        return session_id

    def _find(self, session_id: str, api_key: str) -> _Entry:
        cur = self._current
        if cur is None or cur.session_id != session_id:
            raise UnknownSession
        if not hmac.compare_digest(cur.key_digest, _digest(api_key)):
            raise UnknownSession  # same answer as unknown: do not reveal other keys' sessions
        return cur

    async def stop(self, session_id: str, api_key: str) -> None:
        self._find(session_id, api_key)
        await self._stop_current()

    async def stop_current(self, api_key: str) -> str:
        """Stop whatever session this key owns (for stop requests that carry no session id)."""
        cur = self._current
        if cur is None:
            raise UnknownSession
        self._find(cur.session_id, api_key)
        await self._stop_current()
        return cur.session_id

    def touch(self, session_id: str, api_key: str) -> None:
        self._find(session_id, api_key).last_activity = self._clock()

    async def expire_idle(self) -> bool:
        cur = self._current
        if cur is not None and self._clock() - cur.last_activity >= cur.idle_timeout_s:
            log.info("session %s idle for %ss, stopping", cur.session_id, cur.idle_timeout_s)
            await self._stop_current()
            return True
        return False

    async def _stop_current(self) -> None:
        cur, self._current = self._current, None
        if cur is not None:
            await self._starter.stop(cur.session_id)
