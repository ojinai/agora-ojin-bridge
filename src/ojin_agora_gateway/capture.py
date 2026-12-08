"""DEAD ROUTE (kept for its tests and as a record): the generic avatar vendor route does not work,
because the Agora engine never delivers TTS audio to the vendor. The live path is the no-vendor
route, see docs/no-vendor-route.md, `manager.py` and `bridge_worker.py`.

Contract-capture stub: records whatever Agora sends to the vendor base URL.

It accepts any method on any path, appends one JSON line per request to a file (secrets
redacted to their first 4 characters) and replies with a configurable 200 JSON body.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response

from .redact import redact_headers, redact_json, redact_query, redact_text

DEFAULT_MAX_BODY = 64 * 1024
ALL_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]


def create_capture_app(
    log_path: Path,
    reply: Any = None,
    max_body: int = DEFAULT_MAX_BODY,
    start_reply: Any = None,
) -> FastAPI:
    """`reply` answers every path; `start_reply` (if given) answers POST .../session/start."""
    reply = {} if reply is None else reply
    first_ts: list[float] = []
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    async def read_bounded(request: Request) -> tuple[bytes, bool]:
        chunks: list[bytes] = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > max_body:
                chunks.append(chunk[: max_body - (size - len(chunk))])
                return b"".join(chunks), True
            chunks.append(chunk)
        return b"".join(chunks), False

    @app.api_route("/{path:path}", methods=ALL_METHODS)
    async def capture(request: Request, path: str) -> Response:
        body, truncated = await read_bounded(request)
        text = body.decode("utf-8", errors="replace")
        parsed: Any = None
        if not truncated:
            try:
                parsed = redact_json(json.loads(text))
            except ValueError:
                parsed = None
        now = time.time()
        if not first_ts:
            first_ts.append(now)
        answer = (
            start_reply
            if (start_reply is not None and request.method == "POST" and path.endswith("session/start"))
            else reply
        )
        record = {
            "ts": now,
            "t_rel_s": round(now - first_ts[0], 3),
            "method": request.method,
            "path": "/" + path,
            "query": redact_query(request.query_params.multi_items()),
            "headers": redact_headers([(k, v) for k, v in request.headers.items()]),
            "body_json": parsed,
            # Non-JSON or truncated bodies: pattern-redacted text, bounded to 1024 characters.
            "body_text": None if parsed is not None else redact_text(text[:1024]),
            "body_bytes": len(body),
            "body_truncated": truncated,
            "answered": None if request.method == "HEAD" else answer,
        }
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        if request.method == "HEAD":
            return Response(status_code=200)
        return Response(content=json.dumps(answer), media_type="application/json")

    return app


def app_from_env() -> FastAPI:
    """uvicorn factory: CAPTURE_LOG, CAPTURE_REPLY_JSON, CAPTURE_MAX_BODY."""
    return create_capture_app(
        Path(os.environ.get("CAPTURE_LOG", "capture.jsonl")),
        json.loads(os.environ.get("CAPTURE_REPLY_JSON", "{}")),
        int(os.environ.get("CAPTURE_MAX_BODY", DEFAULT_MAX_BODY)),
    )
