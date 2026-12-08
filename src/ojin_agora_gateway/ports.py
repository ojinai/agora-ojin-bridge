"""DEAD ROUTE (kept for its tests and as a record): the generic avatar vendor route does not work,
because the Agora engine never delivers TTS audio to the vendor. The live path is the no-vendor
route, see docs/no-vendor-route.md, `manager.py` and `bridge_worker.py`.

Injectable seams. Real implementations come later; tests use mocks."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class StartContext:
    """What the (future) per-session Agora worker needs. Contains secrets: never log it."""

    session_id: str
    ojin_face_config_id: str
    api_key: str = field(repr=False)
    app_id: str
    token: str = field(repr=False)
    channel: str
    uid: str
    agora_agent_id: str
    quality: str = "high"
    video_encoding: str = "H264"


class KeyValidator(Protocol):
    async def validate(self, api_key: str) -> bool:
        """True if the key is valid. Raise on infrastructure failure (never return False)."""


class FaceResolver(Protocol):
    async def resolve(self, api_key: str, avatar_id: str) -> str | None:
        """Ojin face config id for avatar_id, or None if unknown. Raise on failure."""


class SessionStarter(Protocol):
    async def start(self, ctx: StartContext) -> None:
        """Start an Ojin avatar session and spawn the Agora worker (ctx.session_id names it)."""

    async def stop(self, session_id: str) -> None: ...
