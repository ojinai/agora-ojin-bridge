"""M1 live proof: real Agora test agent speaks a greeting; a Docker worker joins as the avatar uid with the
token Agora supplies in /session/start and dumps the agent audio to a WAV under evidence/.

    AGORA_CAPTURE_APPROVED=yes uv run python scripts/live_m1.py --live
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import capture_run as cr  # noqa: E402
from fastapi import (
    FastAPI,
    Request,
)  # module level: FastAPI cannot resolve a locally imported Request under postponed annotations

from ojin_agora_gateway.spawner import docker_run  # noqa: E402

EVIDENCE = Path(__file__).resolve().parent.parent / "evidence"


def make_app(state: dict):
    app = FastAPI()

    @app.middleware("http")
    async def _log(request, call_next):
        resp = await call_next(request)
        print(f"stub: {request.method} {request.url.path} -> {resp.status_code}", flush=True)
        return resp

    @app.get("/vendor/ping")
    async def ping():
        return {"ok": True}

    @app.post("/vendor/session/start")
    async def start(req: Request):
        body = await req.json()
        s = body["agora_settings"]
        if state.get("proc") is None:
            state["start_at"] = time.monotonic()
            state["proc"] = docker_run(
                {
                    "AGORA_APP_ID": s["app_id"],
                    "AGORA_TOKEN": s["token"],
                    "AGORA_CHANNEL": s["channel"],
                    "AGORA_UID": str(s["uid"]),
                    "WORKER_OUT_DIR": "/evidence",
                    "WORKER_MAX_SECONDS": "40",
                    **state.get("bridge_env", {}),  # no-vendor bridge: WORKER_MODE and Ojin settings
                },
                name="ojin-agora-worker-m1",
                mounts=((str(EVIDENCE), "/evidence"),),
                stdout=open(EVIDENCE / "worker_m1.log", "wb"),
            )
        if state.get("user_proc") is None and state.get("user_token"):
            # A second participant as the app's user (uid 100) in case the agent only publishes with a user present.
            state["user_proc"] = docker_run(
                {
                    "AGORA_APP_ID": s["app_id"],
                    "AGORA_TOKEN": state["user_token"](s["channel"]),
                    "AGORA_CHANNEL": s["channel"],
                    "AGORA_UID": "100",
                    "WORKER_OUT_DIR": "/evidence/u100",
                    "WORKER_MAX_SECONDS": "38",
                },
                name="ojin-agora-user-m1",
                mounts=((str(EVIDENCE), "/evidence"),),
                **({"cmd": ("python", "-m", "ojin_agora_gateway.viewer")} if state.get("bridge_env") else {}),
                stdout=open(EVIDENCE / "user_m1.log", "wb"),
            )
        return {
            "session_id": "m1",
            "status": "started",
            "ready": True,
            "ws_url": state.get("ws_url", ""),
            "audio_sample_rate": 24000,
        }

    @app.api_route("/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False)
    async def _catch_all(rest: str, req: Request):
        if rest != "vendor/session/start" and rest != "vendor/ping":
            print(f"stub CATCHALL: {req.method} /{rest} body={(await req.body())[:200]!r}", flush=True)
        return {}

    @app.websocket("/{rest:path}")
    async def _ws(ws, rest: str):
        print(f"stub WEBSOCKET: /{rest}", flush=True)
        await ws.close()

    return app


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true")
    args = ap.parse_args()
    # OJIN_BRIDGE=1 selects the no-vendor bridge (worker uid 2 publishes the Ojin avatar; uid 100 is the viewer).
    if not args.live or os.environ.get(cr.APPROVAL_VAR) != "yes":
        print("dry run: nothing started (needs --live and AGORA_CAPTURE_APPROVED=yes)")
        return 0
    import agora_agent as sdk
    import uvicorn
    from agora_agent.agentkit import generate_rtc_token

    EVIDENCE.mkdir(exist_ok=True)
    creds = cr.load_secrets(cr.REQUIRED_ENV)
    plan = cr.Plan(channel=f"ojin-m1-{int(time.time())}", llm="managed", idle_timeout=60, expires_in=300)

    state: dict = {
        "proc": None,
        "user_proc": None,
        "user_token": lambda ch: generate_rtc_token(
            creds["AGORA_APP_ID"], creds["AGORA_APP_CERTIFICATE"], ch, 100, 1, 600
        ),
    }
    if os.environ.get("OJIN_BRIDGE"):  # no-vendor route: worker bridges agent audio to Ojin; uid 100 views
        os.environ["OJIN_CONTROL_NO_AVATAR"] = "1"
        ojin_key = cr.load_secrets(["OJIN_API_KEY"]).get("OJIN_API_KEY")
        if not ojin_key:
            print("OJIN_API_KEY missing", file=sys.stderr)
            return 2
        state["bridge_env"] = {
            "WORKER_MODE": "bridge",
            "OJIN_API_KEY": ojin_key,  # goes into the container via the temp env-file, never argv or logs
            "OJIN_FACE_CONFIG_ID": os.environ.get("OJIN_FACE_CONFIG_ID", ""),
        }
    server = uvicorn.Server(uvicorn.Config(make_app(state), host="127.0.0.1", port=cr.STUB_PORT, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    time.sleep(1)
    tunnel = session = None
    try:
        tunnel, plan.tunnel_url = cr.start_tunnel()
        print("tunnel up")
        import httpx

        for _ in range(30):  # wait until the tunnel hostname resolves and reaches the stub
            try:
                if httpx.get(plan.tunnel_url + "/vendor/ping", timeout=3).status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(1)
        else:
            # This Mac may not resolve a fresh trycloudflare name for a while; Agora reaches it from outside,
            # so a failed local check is a warning, not a reason to stop (the first capture run worked the same way).
            print("warning: tunnel hostname not reachable from this machine yet; continuing")
        print("tunnel check finished")
        _c, agent = cr.build_agent(sdk, creds, plan)
        session = agent.create_session(
            channel=plan.channel,
            agent_uid=plan.agent_uid,
            remote_uids=plan.remote_uids,
            name=f"ojin-m1-{int(time.time())}",
            idle_timeout=plan.idle_timeout,
            expires_in=plan.expires_in,
        )
        t_agent = time.monotonic()
        print("agent started", session.start())
        if os.environ.get("OJIN_CONTROL_NO_AVATAR"):
            import httpx as _h

            _h.post(
                f"http://127.0.0.1:{cr.STUB_PORT}/vendor/session/start",
                json={
                    "agora_settings": {
                        "app_id": creds["AGORA_APP_ID"],
                        "channel": plan.channel,
                        "uid": "2",
                        "token": generate_rtc_token(
                            creds["AGORA_APP_ID"], creds["AGORA_APP_CERTIFICATE"], plan.channel, 2, 1, 600
                        ),
                    }
                },
            )
        deadline = time.monotonic() + 90
        said = 0
        next_say = None
        while time.monotonic() < deadline:
            p = state["proc"]
            if p is not None and p.poll() is not None:
                break
            # The greeting is spoken before the worker has joined; speak again once it is connected.
            log = EVIDENCE / "worker_m1.log"
            joined = log.exists() and b"connect() returned 0" in log.read_bytes()
            if joined and next_say is None:
                next_say = time.monotonic() + 3
            if next_say is not None and said < 3 and time.monotonic() >= next_say:
                try:
                    session.say(
                        f"This is test sentence number {said + 1} for the avatar worker. Can you hear me clearly?"
                    )
                    print(f"agent said test sentence {said + 1}", flush=True)
                except Exception as exc:  # noqa: BLE001
                    print("say failed:", type(exc).__name__, str(exc)[-400:], flush=True)
                said += 1
                next_say = time.monotonic() + 9
            time.sleep(0.5)
        for label, fn in (
            ("status", getattr(session, "status", None)),
            ("info", getattr(session, "get_info", None)),
            ("turns", getattr(session, "get_turns", None)),
            ("history", getattr(session, "get_history", None)),
        ):
            try:
                print(f"agent {label}:", str(fn())[:1200] if fn else "n/a", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"agent {label} failed:", type(exc).__name__, str(exc)[-500:], flush=True)
        print("worker exit code:", state["proc"].poll() if state["proc"] else "never started")
        if state.get("start_at"):
            print(f"start request arrived {state['start_at'] - t_agent:.1f}s after agent start")
    finally:
        if session is not None:
            cr._stop_session(session, print)
        if state["proc"] is not None and state["proc"].poll() is None:
            os.system("docker rm -f ojin-agora-worker-m1 >/dev/null 2>&1")
        if state.get("user_proc") is not None:
            os.system("docker rm -f ojin-agora-user-m1 >/dev/null 2>&1")
        if tunnel is not None:
            cr.stop_proc(tunnel)
        server.should_exit = True
    return 0


if __name__ == "__main__":
    sys.exit(main())
