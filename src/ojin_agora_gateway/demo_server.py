"""Local demo server: a browser talks to the Ojin avatar through the no-vendor route (docs/demo.md).

`create_app` is network-free and takes everything external as arguments, so it is unit-tested with fakes. Secrets
(Ojin key, App Certificate) stay inside the objects passed in; the only credential that leaves the process is the
10-minute RTC token minted for the browser's uid. One session at a time; everything is stopped on shutdown.
"""

from __future__ import annotations

import logging
import secrets
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .manager import OJIN_FAILED_EXIT, SessionConfig, SessionManager
from .sessions import Busy

log = logging.getLogger("ojin_agora_gateway.demo")

DEMO_DIR = Path(__file__).resolve().parent.parent.parent / "demo"
USER_UID = 100
AGENT_UID = 1
WORKER_UID = 2
TOKEN_TTL_S = 600
ALLOWED_HOSTS = ("127.0.0.1", "localhost", "testserver")
GREETING = "Hello! I am Max. What would you like to talk about?"
OJIN_FAILED_MESSAGE = (
    "The Ojin session could not start. Check OJIN_API_KEY and OJIN_FACE_CONFIG_ID (it must exist for that key); "
    "details are in the worker log."
)
WORKER_STOPPED_MESSAGE = "The avatar worker stopped before the avatar appeared; see the worker log."
SYSTEM_PROMPT = "You are Max, a friendly assistant. Keep every answer to one or two short sentences."


def create_app(
    *,
    manager: SessionManager,
    minter: Any,
    ojin_api_key: str,
    face_id: str,
    static_dir: Path | None = DEMO_DIR,
    worker_env: dict[str, str] | None = None,
    allowed_hosts: tuple[str, ...] = ALLOWED_HOSTS,
) -> FastAPI:
    lock = threading.Lock()  # held while a session is being created, so two clicks cannot race
    current: dict[str, str] = {}  # session_id -> channel; at most one entry

    def reap_if_dead() -> None:
        """Forget a session whose worker already exited (max seconds reached or crashed), so the demo is not stuck."""
        for sid in list(manager.sessions):
            s = manager.sessions[sid]
            if not s.worker_alive():
                log.info("session %s: worker exited, cleaning up", sid)
                manager.stop(sid)
                current.pop(sid, None)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            manager.stop_all()
            current.clear()

    app = FastAPI(title="ojin-agora-demo", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def local_hosts_only(request: Request, call_next: Any) -> Any:
        host = (request.headers.get("host") or "").rsplit(":", 1)[0].strip("[]")
        if host not in allowed_hosts:  # blocks DNS-rebinding pages from reaching the local API
            return JSONResponse({"error": "forbidden host"}, status_code=403)
        return await call_next(request)

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        reap_if_dead()
        return {
            "ok": True,
            "busy": bool(manager.sessions),
            "session_id": next(iter(manager.sessions), None),
        }

    @app.post("/api/session")
    def start_session() -> dict[str, Any]:
        if not lock.acquire(blocking=False):
            raise HTTPException(409, "a session is already starting")
        try:
            reap_if_dead()
            if manager.sessions:
                raise HTTPException(409, "a session is already running; stop it first")
            channel = f"ojin-demo-{secrets.token_hex(4)}"
            cfg = SessionConfig(
                channel=channel,
                ojin_face_config_id=face_id,
                ojin_api_key=ojin_api_key,
                agent_uid=str(AGENT_UID),
                worker_uid=str(WORKER_UID),
                remote_uids=(str(USER_UID),),
                token_ttl_s=TOKEN_TTL_S,
                worker_max_seconds=TOKEN_TTL_S,
                greeting=GREETING,
                system_prompt=SYSTEM_PROMPT,
                worker_env=dict(worker_env or {}),
            )
            try:
                token = minter.mint(channel, str(USER_UID), TOKEN_TTL_S)
                session = manager.create(cfg)
            except Busy:
                raise HTTPException(409, "a session is already running; stop it first") from None
            except Exception as e:  # noqa: BLE001  never echo the message: it could carry a credential
                log.warning("session start failed: %s", type(e).__name__)
                raise HTTPException(502, "could not start the session; see the server log") from None
            current[session.session_id] = channel
            return {
                "session_id": session.session_id,
                "app_id": manager.app_id,
                "channel": channel,
                "uid": USER_UID,
                "token": token,
                "expires_in_s": TOKEN_TTL_S,
                "uids": {"agent": AGENT_UID, "avatar": WORKER_UID, "user": USER_UID, "play": WORKER_UID},
            }
        finally:
            lock.release()

    @app.get("/api/session/{session_id}/status")
    def session_status(session_id: str) -> dict[str, Any]:
        """Is the worker still running? A fixed, secret-free message says why not. The session stays until stopped."""
        session = manager.sessions.get(session_id)
        if session is None:
            raise HTTPException(404, "unknown session")
        code = session.worker_exit_code()
        if code is None:
            return {"state": "running", "error": None}
        log.info("session %s: worker exited with code %s", session_id, code)
        return {"state": "ended", "error": OJIN_FAILED_MESSAGE if code == OJIN_FAILED_EXIT else WORKER_STOPPED_MESSAGE}

    @app.post("/api/session/{session_id}/stop")
    def stop_session(session_id: str) -> dict[str, Any]:
        if session_id not in manager.sessions:
            raise HTTPException(404, "unknown session")
        failed = manager.stop(session_id)
        current.pop(session_id, None)
        return {"stopped": True, "failed_steps": failed}

    if static_dir is not None and static_dir.is_dir():
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="demo")
    return app
