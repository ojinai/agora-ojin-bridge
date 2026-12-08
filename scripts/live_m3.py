"""M3 live run (no-vendor route): session manager starts an avatar-less Agora agent plus the bridge worker (uid 2);
the agent says 3 sentences; a headless viewer (uid 100) records 40 s of uid 2 into a playable MP4.

    AGORA_CAPTURE_APPROVED=yes uv run python scripts/live_m3.py --live

Needs Docker image ojin-agora-worker:amd64 (ffmpeg is in it). The repo's src/ is mounted over /app/src, so edited code
runs without a rebuild. Secrets are read by name from the env-secrets file: AGORA_APP_ID, AGORA_APP_CERTIFICATE,
OJIN_API_KEY and OJIN_FACE_CONFIG_ID. Output: evidence/m3/ (worker log, viewer/viewer_uid2.mp4, timestamps JSON).
Costs: one Agora ConvoAI agent for about 2 minutes (STT + TTS minutes, LLM is Agora-managed) and one Ojin
session; see docs/no-vendor-route.md.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))
import capture_run as cr  # noqa: E402

from ojin_agora_gateway.adapters import AgoraAgentLauncher, DockerWorkerSpawner, RtcTokenMinter  # noqa: E402
from ojin_agora_gateway.manager import SessionConfig, SessionManager  # noqa: E402
from ojin_agora_gateway.spawner import docker_run  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "evidence" / "m3"
IMAGE = "ojin-agora-worker:amd64"
PLATFORM = "linux/amd64"
VIEWER_SECONDS = 70  # covers the Ojin cold start (~20 s after the viewer joins) plus three sentences
SENTENCES = (
    "This is the first test sentence. I am speaking so that you can check whether my lips match the sound.",
    "Here is the second sentence, a little longer, with a few more words to move the mouth around.",
    "And this is the third and last sentence, thank you for watching this short test.",
)
MOUNTS = ((str(OUT.parent), "/evidence"), (str(ROOT / "src"), "/app/src:ro"))


def parse_worker_summary(log_text: str) -> dict[str, Any]:
    """The worker prints `SUMMARY {...}` (a Python dict repr) on exit; {} if it did not get that far."""
    for line in reversed(log_text.splitlines()):
        if line.startswith("SUMMARY "):
            try:
                return ast.literal_eval(line[len("SUMMARY ") :])
            except (ValueError, SyntaxError):
                return {}
    return {}


def format_summary(viewer: dict[str, Any], worker: dict[str, Any], mp4: Path) -> str:
    v = (viewer.get("video") or {}).get("2", {})
    av = viewer.get("av") or {}
    lines = [
        "=== M3 summary ===",
        f"viewer joined: {viewer.get('joined')}",
        f"video uid 2: {v.get('frames', 0)} frames, {v.get('fps', 0)} fps, {v.get('width')}x{v.get('height')}",
        f"audio uid 2 (viewer): {(viewer.get('audio') or {}).get('2', {}).get('duration_s', 0)} s; "
        f"uid 1 heard by viewer: {'1' in (viewer.get('audio') or {})}  (client must ignore it)",
        f"A/V offset estimate: {av.get('offset_ms')} ms (positive = video late), correlation {av.get('correlation')}",
        f"first speech audio at {av.get('audio_first_speech_t')} s, first video motion at "
        f"{av.get('video_first_motion_t')} s (relative to the first video frame)",
        f"push errors (worker): {worker.get('push_errors', 'n/a (no worker SUMMARY)')}; "
        f"ojin error: {worker.get('ojin_error') or 'none'}; worker video frames published: "
        f"{worker.get('video_frames_published', 'n/a')}",
        f"MP4: {mp4 if mp4.exists() else 'NOT WRITTEN, see viewer log'}",
    ]
    return "\n".join(lines)


def face_id(env: dict[str, str]) -> str:
    """The Ojin face to render: OJIN_FACE_CONFIG_ID (required, no default)."""
    face = env.get("OJIN_FACE_CONFIG_ID")
    if not face:
        raise ValueError("OJIN_FACE_CONFIG_ID is required: create a face in the Ojin dashboard and use its config id")
    return face


def worker_env(env: dict[str, str]) -> dict[str, str]:
    """Extra worker env: M3_DOWNSCALE -> WORKER_VIDEO_DOWNSCALE (1 = full 800x1440), M3_AUDIO_DELAY_MS ->
    WORKER_AUDIO_DELAY_MS (positive delays published audio relative to video)."""
    out = {"WORKER_OUT_DIR": "/evidence/m3/worker"}
    if env.get("OJIN_WS_URL"):  # Ojin endpoint; the worker defaults to wss://models.ojin.ai/realtime
        out["OJIN_WS_URL"] = env["OJIN_WS_URL"]
    for src, dst in (("M3_DOWNSCALE", "WORKER_VIDEO_DOWNSCALE"), ("M3_AUDIO_DELAY_MS", "WORKER_AUDIO_DELAY_MS")):
        if env.get(src):
            out[dst] = env[src]
    return out


def wait_for(path: Path, needle: bytes, timeout: float, alive=lambda: True) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end and alive():
        if path.exists() and needle in path.read_bytes():
            return True
        time.sleep(0.5)
    return path.exists() and needle in path.read_bytes()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true")
    args = ap.parse_args()
    if not args.live or os.environ.get(cr.APPROVAL_VAR) != "yes":
        print(f"dry run: nothing started (needs --live and {cr.APPROVAL_VAR}=yes). Output would go to {OUT}")
        return 0
    creds = cr.load_secrets([*cr.REQUIRED_ENV, "OJIN_API_KEY"])
    missing = [n for n in (*cr.REQUIRED_ENV, "OJIN_API_KEY") if n not in creds]
    if missing:
        print("missing credentials (names):", ", ".join(missing), file=sys.stderr)
        return 2
    import agora_agent as sdk

    OUT.mkdir(parents=True, exist_ok=True)
    worker_log = OUT / "worker.log"
    worker_log.write_bytes(b"")
    viewer_log = OUT / "viewer.log"
    viewer_log.write_bytes(b"")
    mgr = SessionManager(
        app_id=creds["AGORA_APP_ID"],
        launcher=AgoraAgentLauncher(sdk, creds, llm="managed"),
        minter=RtcTokenMinter(creds["AGORA_APP_ID"], creds["AGORA_APP_CERTIFICATE"]),
        spawner=DockerWorkerSpawner(
            image=IMAGE, platform=PLATFORM, mounts=MOUNTS, stdout_for=lambda _n: open(worker_log, "ab")
        ),
    )
    cfg = SessionConfig(
        channel=f"ojin-m3-{int(time.time())}",
        ojin_face_config_id=face_id(os.environ),
        ojin_api_key=creds["OJIN_API_KEY"],
        worker_max_seconds=150,
        worker_env=worker_env(os.environ),
    )
    session = viewer = None
    try:
        session = mgr.create(cfg)
        print("session", session.session_id, "channel", cfg.channel, flush=True)
        if not wait_for(worker_log, b"subscribe_all_audio() returned", 90, lambda: session.worker_alive()):
            print("worker never joined the channel; see", worker_log, file=sys.stderr)
            return 1
        print("worker joined; starting viewer (the agent leaves after 60 s alone)", flush=True)
        minter = RtcTokenMinter(creds["AGORA_APP_ID"], creds["AGORA_APP_CERTIFICATE"])
        viewer = docker_run(
            {
                "AGORA_APP_ID": creds["AGORA_APP_ID"],
                "AGORA_TOKEN": minter.mint(cfg.channel, "100", 600),
                "AGORA_CHANNEL": cfg.channel,
                "AGORA_UID": "100",
                "WORKER_OUT_DIR": "/evidence/m3/viewer",
                "WORKER_MAX_SECONDS": str(VIEWER_SECONDS),
                "VIEWER_RECORD_UID": "2",
            },
            name="ojin-agora-viewer-m3",
            image=IMAGE,
            platform=PLATFORM,
            mounts=MOUNTS,
            cmd=("python", "-m", "ojin_agora_gateway.viewer"),
            stdout=open(viewer_log, "ab"),
        )
        wait_for(viewer_log, b"subscribe_all_video", 20, lambda: viewer.poll() is None)
        # The worker opens the Ojin session when the viewer (a non-agent user) joins. Speaking before it is ready
        # would still work (the worker buffers up to 20 s), but waiting keeps the recording free of the cold-start gap.
        time.sleep(2)
        for i, text in enumerate(SENTENCES, 1):
            try:
                session.say(text)
                print(f"agent said sentence {i}", flush=True)
            except Exception as e:  # noqa: BLE001
                print(f"say {i} failed: {type(e).__name__} {str(e)[-300:]}", flush=True)
            time.sleep(10)
        try:
            viewer.wait(timeout=VIEWER_SECONDS + 30)
        except subprocess.TimeoutExpired:
            print("viewer did not exit in time", file=sys.stderr)
        # Stop the agent first: the worker sees uid 1 leave, drains and prints its SUMMARY (push errors).
        session.agent.stop()
        end = time.monotonic() + 25
        while session.worker_alive() and time.monotonic() < end:
            time.sleep(0.5)
    finally:
        if viewer is not None:
            os.system("docker rm -f ojin-agora-viewer-m3 >/dev/null 2>&1")
        if session is not None:
            mgr.stop(session.session_id)
    vs = OUT / "viewer" / "viewer_summary.json"
    viewer_summary = json.loads(vs.read_text()) if vs.exists() else {}
    print(format_summary(viewer_summary, parse_worker_summary(worker_log.read_text(errors="replace")),
                         OUT / "viewer" / "viewer_uid2.mp4"))  # fmt: skip
    return 0


if __name__ == "__main__":
    sys.exit(main())
