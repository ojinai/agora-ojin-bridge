"""DEAD ROUTE (kept for its tests and as a record): the generic avatar vendor route does not work,
because the Agora engine never delivers TTS audio to the vendor. The live path is the no-vendor
route, see docs/no-vendor-route.md, `manager.py` and `bridge_worker.py`.

Request models for the vendor endpoint. OBSERVED: shape captured live from Agora on 27 Nov 2026."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

_ID = r"^[A-Za-z0-9_.:-]{1,128}$"
_CHANNEL = r"^[A-Za-z0-9 !#$%&()+\-:;<=>.?@\[\]^_{}|~,]{1,64}$"

DEFAULT_IDLE_TIMEOUT_S = 120
MIN_IDLE_TIMEOUT_S = 10
MAX_IDLE_TIMEOUT_S = 3600


class AgoraSettings(BaseModel):
    # Unknown fields are tolerated and ignored (never logged).
    model_config = ConfigDict(extra="ignore")

    app_id: Annotated[str, Field(pattern=r"^[0-9a-fA-F]{32}$")]
    token: Annotated[str, Field(max_length=2048)]
    channel: Annotated[str, Field(pattern=_CHANNEL)]
    # Observed as a string ("2") even though enable_string_uid is false.
    uid: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
    enable_string_uid: bool = False


class SessionStartRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    avatar_id: Annotated[str, Field(pattern=_ID)]
    quality: Literal["low", "medium", "high"] = "high"
    version: Annotated[str, Field(pattern=r"^v[0-9]{1,3}$")] = "v1"
    video_encoding: Literal["H264", "VP8"] = "H264"
    activity_idle_timeout: Annotated[int, Field(ge=MIN_IDLE_TIMEOUT_S, le=MAX_IDLE_TIMEOUT_S, strict=True)] = (
        DEFAULT_IDLE_TIMEOUT_S
    )
    area: Annotated[str, Field(pattern=r"^[A-Z]{2,16}$")] = "GLOBAL"
    agora_settings: AgoraSettings
    agora_agent_id: Annotated[str, Field(pattern=_ID)]
