"""Run the local browser demo (no-vendor route). Binds 127.0.0.1 only. See docs/demo.md.

    AGORA_CAPTURE_APPROVED=yes uv run python scripts/demo_server.py --live

Needs Docker image ojin-agora-worker:amd64 (src/ is mounted over /app/src). Secrets are read by name from the
env file (AGORA_ENV_SECRETS_FILE, default .env in the repo root) or the process environment: AGORA_APP_ID,
AGORA_APP_CERTIFICATE, OJIN_API_KEY, OJIN_FACE_CONFIG_ID. Optional: OJIN_WS_URL (default: the Ojin realtime endpoint).
The App ID and a 10-minute token reach the browser; the rest never.
Without --live nothing is started. One session at a time; the session is stopped when the server exits.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import capture_run as cr  # noqa: E402
import live_m3 as m3  # noqa: E402

from ojin_agora_gateway.adapters import AgoraAgentLauncher, DockerWorkerSpawner, RtcTokenMinter  # noqa: E402
from ojin_agora_gateway.demo_server import create_app  # noqa: E402
from ojin_agora_gateway.manager import SessionManager  # noqa: E402

OUT = m3.ROOT / "evidence" / "demo"
MOUNTS = ((str(OUT.parent), "/evidence"), (str(m3.ROOT / "src"), "/app/src:ro"))
HOST = "127.0.0.1"  # fixed on purpose: the API starts paid sessions


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()
    if not args.live or os.environ.get(cr.APPROVAL_VAR) != "yes":
        print(
            f"dry run: nothing started (needs --live and {cr.APPROVAL_VAR}=yes). Would serve http://{HOST}:{args.port}"
        )
        return 0
    optional = cr.load_secrets(["OJIN_FACE_CONFIG_ID", "OJIN_WS_URL"])  # also read from .env, not only the process env
    env = {**optional, **os.environ}
    creds = cr.load_secrets([*cr.REQUIRED_ENV, "OJIN_API_KEY"])
    missing = [n for n in (*cr.REQUIRED_ENV, "OJIN_API_KEY") if n not in creds]
    if not env.get("OJIN_FACE_CONFIG_ID"):
        missing.append("OJIN_FACE_CONFIG_ID")
    if missing:
        print("missing credentials (names):", ", ".join(missing), file=sys.stderr)
        return 2
    import agora_agent as sdk
    import uvicorn

    # Session lines (agent id; on stop, what the agent heard and said) in UTC, to line up with the worker log.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s.%(msecs)03d %(name)s %(message)s", datefmt="%H:%M:%S")
    logging.Formatter.converter = time.gmtime

    OUT.mkdir(parents=True, exist_ok=True)
    worker_log = OUT / f"worker-{int(time.time())}.log"
    mgr = SessionManager(
        app_id=creds["AGORA_APP_ID"],
        launcher=AgoraAgentLauncher(sdk, creds, llm="managed"),
        minter=RtcTokenMinter(creds["AGORA_APP_ID"], creds["AGORA_APP_CERTIFICATE"]),
        spawner=DockerWorkerSpawner(
            image=m3.IMAGE, platform=m3.PLATFORM, mounts=MOUNTS, stdout_for=lambda _n: open(worker_log, "ab")
        ),
    )
    app = create_app(
        manager=mgr,
        minter=RtcTokenMinter(creds["AGORA_APP_ID"], creds["AGORA_APP_CERTIFICATE"]),
        ojin_api_key=creds["OJIN_API_KEY"],
        face_id=m3.face_id(env),
        worker_env={**m3.worker_env(env), "WORKER_OUT_DIR": "/evidence/demo/worker"},
    )
    print(
        f"demo on http://{HOST}:{args.port}  (worker log: {worker_log}); Ctrl+C stops any running session", flush=True
    )
    try:
        uvicorn.run(app, host=HOST, port=args.port, log_level="info")
    finally:
        mgr.stop_all()  # belt and braces: the app lifespan already does this
    return 0


if __name__ == "__main__":
    sys.exit(main())
