"""DEAD ROUTE (kept for its tests and as a record): the generic avatar vendor route does not work,
because the Agora engine never delivers TTS audio to the vendor. The live path is the no-vendor
route, see docs/no-vendor-route.md, `manager.py` and `bridge_worker.py`.

Vendor endpoint Agora calls for the `generic` avatar vendor.

OBSERVED (captured live from Agora on 27 Nov 2026): `POST <api_base_url>/session/start`, auth in
the `x-api-key` header (the vendor api_key), JSON body as in `models.SessionStartRequest`.
OBSERVED on stop (second live capture): Agora sends NOTHING to the vendor when the agent is stopped via its
REST API, so there is no known stop route; the session ends via the idle timeout. INFERRED (not yet seen): the
response Agora expects, errors, interrupts. The stop routes below are tolerant guesses, kept in case Agora
calls one in another path (idle timeout, errors); the capture stub records whatever it really sends.
Prototype, not yet verified end to end.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from .models import SessionStartRequest
from .ports import FaceResolver, KeyValidator, SessionStarter, StartContext
from .sessions import Busy, SessionRegistry, UnknownSession

log = logging.getLogger("ojin_agora_gateway")

MAX_BODY = 16 * 1024


@dataclass
class Deps:
    keys: KeyValidator
    faces: FaceResolver
    starter: SessionStarter
    registry: SessionRegistry


def _err(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


def _api_key(request: Request) -> str | None:
    """OBSERVED: Agora sends the vendor api_key as `x-api-key`."""
    return request.headers.get("x-api-key") or None


async def _read_body(request: Request) -> bytes | None:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY:
        return None
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            return None
    return body


def create_vendor_app(deps: Deps, prefix: str = "", sweep_interval_s: float = 5.0) -> FastAPI:
    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async def sweep() -> None:
            while True:
                await asyncio.sleep(sweep_interval_s)
                try:
                    await deps.registry.expire_idle()
                except Exception:
                    log.exception("idle sweep failed")

        task = asyncio.create_task(sweep())
        try:
            yield
        finally:
            task.cancel()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    async def authenticate(request: Request) -> tuple[str | None, JSONResponse | None]:
        key = _api_key(request)
        if key is None:
            return None, _err(401, "missing_api_key", "API key required")
        try:
            ok = await deps.keys.validate(key)
        except Exception:
            log.exception("key validation failed")
            return None, _err(503, "auth_unavailable", "Could not validate the API key")
        if not ok:
            return None, _err(401, "invalid_api_key", "API key rejected")
        return key, None

    @app.post(f"{prefix}/session/start")
    async def start(request: Request) -> JSONResponse:
        key, failure = await authenticate(request)
        if failure or key is None:
            return failure or _err(401, "invalid_api_key", "API key rejected")
        raw = await _read_body(request)
        if raw is None:
            return _err(413, "body_too_large", f"Body exceeds {MAX_BODY} bytes")
        try:
            req = SessionStartRequest.model_validate_json(raw)
        except ValidationError as e:
            # Field locations only: never echo submitted values (they include the RTC token).
            fields = sorted({".".join(str(p) for p in err["loc"]) or "body" for err in e.errors()})
            return _err(422, "invalid_request", "Invalid fields: " + ", ".join(fields))
        try:
            face_id = await deps.faces.resolve(key, req.avatar_id)
        except Exception:
            log.exception("face resolution failed")
            return _err(503, "resolver_unavailable", "Could not resolve avatar_id")
        if face_id is None:
            return _err(404, "unknown_avatar", "avatar_id not found")
        session_id = "sess_" + secrets.token_hex(12)
        ag = req.agora_settings
        ctx = StartContext(
            session_id=session_id,
            ojin_face_config_id=face_id,
            api_key=key,
            app_id=ag.app_id,
            token=ag.token,
            channel=ag.channel,
            uid=ag.uid,
            agora_agent_id=req.agora_agent_id,
            quality=req.quality,
            video_encoding=req.video_encoding,
        )

        async def begin() -> str:
            await deps.starter.start(ctx)
            return session_id

        try:
            await deps.registry.start(key, begin, idle_timeout_s=req.activity_idle_timeout)
        except Busy:
            return _err(409, "busy", "This process already runs a session")
        except Exception:
            log.exception("session start failed")
            return _err(502, "start_failed", "Could not start the avatar session")
        log.info("started session %s for avatar %s agent %s", session_id, req.avatar_id, req.agora_agent_id)
        # INFERRED response shape: Agora accepted `{}`; a session id and status are our addition.
        return JSONResponse({"session_id": session_id, "status": "started"})

    async def stop_any(request: Request, session_id: str | None = None) -> JSONResponse:
        """INFERRED stop. Agora sent no stop request in the live capture (agent stopped via REST).

        Logs method and path only, so the capture stub and these logs show what Agora sends.
        """
        log.info("INFERRED stop route hit: %s %s", request.method, request.url.path)
        key, failure = await authenticate(request)
        if failure or key is None:
            return failure or _err(401, "invalid_api_key", "API key rejected")
        try:
            if session_id is None:
                try:
                    session_id = await deps.registry.stop_current(key)
                except UnknownSession:
                    # Tolerant: nothing to stop is not an error for a teardown call.
                    return JSONResponse({"status": "no_active_session"})
            else:
                await deps.registry.stop(session_id, key)
        except UnknownSession:
            return _err(404, "unknown_session", "Session not found")
        except Exception:
            log.exception("session stop failed")
            return _err(502, "stop_failed", "Could not stop the session")
        return JSONResponse({"session_id": session_id, "status": "stopped"})

    # INFERRED: verb and path of the vendor-side stop are unknown, so accept the plausible ones.
    app.add_api_route(f"{prefix}/session/stop", stop_any, methods=["POST", "DELETE"])
    app.add_api_route(f"{prefix}/session/stop/{{session_id}}", stop_any, methods=["POST", "DELETE"])
    app.add_api_route(f"{prefix}/session/{{session_id}}", stop_any, methods=["POST", "DELETE"])
    return app
