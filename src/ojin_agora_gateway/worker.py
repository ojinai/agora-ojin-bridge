"""Per-session Agora worker. Runs INSIDE the Docker image (the Agora server SDK is Linux only,
one SDK instance per process). Config comes from environment variables (secrets never on a command line).

M1 mode `capture`: join the channel as the avatar uid, subscribe to the agent's audio and dump the PCM to WAV files.
"""

from __future__ import annotations

import math
import os
import struct
import threading
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .manager import OJIN_FAILED_EXIT

SAMPLE_RATE = 16000


@dataclass(frozen=True)
class WorkerConfig:
    app_id: str
    token: str = field(repr=False)
    channel: str
    uid: str
    out_dir: Path = Path("/evidence")
    max_seconds: float = 25.0
    idle_exit_seconds: float = 6.0  # after audio was heard, stop when it has been silent this long
    sample_rate: int = SAMPLE_RATE
    mode: str = "capture"  # capture | bridge
    agent_uid: str = "1"  # bridge: whose audio to forward to Ojin
    ojin_api_key: str = field(default="", repr=False)
    ojin_face_config_id: str = ""
    ojin_ws_url: str = "wss://models.ojin.ai/realtime"
    video_fps: int = 25
    video_downscale: int = 2  # WORKER_VIDEO_DOWNSCALE: decimation of 800x1440; 1 = full
    audio_delay_ms: int = 140  # WORKER_AUDIO_DELAY_MS: > 0 delays audio vs video; 140 judged closest by eye (27 Nov)
    publish_audio: bool = True
    # Barge-in (see barge_in.py). WORKER_BARGE_IN=0 turns it off.
    barge_in: bool = True
    barge_vad_on_rms: float = 500.0  # WORKER_BARGE_VAD_ON_RMS
    barge_vad_off_rms: float = 250.0  # WORKER_BARGE_VAD_OFF_RMS
    barge_min_user_ms: int = 350  # WORKER_BARGE_MIN_USER_MS
    barge_hang_ms: int = 200  # WORKER_BARGE_HANG_MS
    barge_agent_quiet_ms: int = 200  # WORKER_BARGE_AGENT_QUIET_MS
    barge_agent_stop_outstanding_ms: int = 2000  # WORKER_BARGE_AGENT_STOP_OUTSTANDING_MS
    barge_user_recent_ms: int = 1500  # WORKER_BARGE_USER_RECENT_MS
    barge_force_ms: int = 0  # WORKER_BARGE_FORCE_MS (0 = never cut while the agent still talks)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> WorkerConfig:
        env = dict(os.environ) if env is None else env
        missing = [k for k in ("AGORA_APP_ID", "AGORA_TOKEN", "AGORA_CHANNEL", "AGORA_UID") if not env.get(k)]
        if missing:
            raise ValueError(f"missing worker env: {', '.join(missing)}")
        return cls(
            app_id=env["AGORA_APP_ID"],
            token=env["AGORA_TOKEN"],
            channel=env["AGORA_CHANNEL"],
            uid=env["AGORA_UID"],
            out_dir=Path(env.get("WORKER_OUT_DIR", "/evidence")),
            max_seconds=float(env.get("WORKER_MAX_SECONDS", "25")),
            idle_exit_seconds=float(env.get("WORKER_IDLE_EXIT_SECONDS", "6")),
            mode=env.get("WORKER_MODE", "capture"),
            agent_uid=env.get("WORKER_AGENT_UID", "1"),
            ojin_api_key=env.get("OJIN_API_KEY", ""),
            ojin_face_config_id=env.get("OJIN_FACE_CONFIG_ID", ""),
            ojin_ws_url=env.get("OJIN_WS_URL", "wss://models.ojin.ai/realtime"),
            video_fps=int(env.get("WORKER_VIDEO_FPS", "25")),
            video_downscale=int(env.get("WORKER_VIDEO_DOWNSCALE", "2")),
            audio_delay_ms=int(env.get("WORKER_AUDIO_DELAY_MS", "140")),
            publish_audio=env.get("WORKER_PUBLISH_AUDIO", "1") != "0",
            barge_in=env.get("WORKER_BARGE_IN", "1") != "0",
            barge_vad_on_rms=float(env.get("WORKER_BARGE_VAD_ON_RMS", "500")),
            barge_vad_off_rms=float(env.get("WORKER_BARGE_VAD_OFF_RMS", "250")),
            barge_min_user_ms=int(env.get("WORKER_BARGE_MIN_USER_MS", "350")),
            barge_hang_ms=int(env.get("WORKER_BARGE_HANG_MS", "200")),
            barge_agent_quiet_ms=int(env.get("WORKER_BARGE_AGENT_QUIET_MS", "200")),
            barge_agent_stop_outstanding_ms=int(env.get("WORKER_BARGE_AGENT_STOP_OUTSTANDING_MS", "2000")),
            barge_user_recent_ms=int(env.get("WORKER_BARGE_USER_RECENT_MS", "1500")),
            barge_force_ms=int(env.get("WORKER_BARGE_FORCE_MS", "0")),
        )


def rms_s16(pcm: bytes) -> float:
    n = len(pcm) // 2
    if n == 0:
        return 0.0
    samples = struct.unpack(f"<{n}h", pcm[: n * 2])
    return math.sqrt(sum(s * s for s in samples) / n)


class WavDumper:
    """One mono s16 WAV per remote uid. Thread-safe: SDK callbacks arrive on SDK threads."""

    def __init__(self, out_dir: Path, sample_rate: int = SAMPLE_RATE, prefix: str = "agent_audio"):
        self.out_dir, self.rate, self.prefix = out_dir, sample_rate, prefix
        self._files: dict[str, wave.Wave_write] = {}
        self._lock = threading.Lock()
        self.last_audio_at: float | None = None
        self.stats: dict[str, dict[str, float]] = {}

    def write(self, uid: str, pcm: bytes) -> None:
        with self._lock:
            w = self._files.get(uid)
            if w is None:
                self.out_dir.mkdir(parents=True, exist_ok=True)
                w = wave.open(str(self.out_dir / f"{self.prefix}_uid{uid}.wav"), "wb")
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(self.rate)
                self._files[uid] = w
                self.stats[uid] = {"samples": 0, "sumsq": 0.0, "first_at": time.monotonic()}
            w.writeframes(pcm)
            st = self.stats[uid]
            n = len(pcm) // 2
            if n:
                vals = struct.unpack(f"<{n}h", pcm[: n * 2])
                st["samples"] += n
                st["sumsq"] += sum(v * v for v in vals)
                if rms_s16(pcm) > 200:  # speech-ish energy, not digital silence
                    self.last_audio_at = time.monotonic()

    def close(self) -> dict[str, dict[str, float]]:
        with self._lock:
            for w in self._files.values():
                w.close()
            self._files.clear()
        out = {}
        for uid, st in self.stats.items():
            n = st["samples"]
            out[uid] = {
                "duration_s": round(n / self.rate, 3),
                "rms": round(math.sqrt(st["sumsq"] / n), 1) if n else 0.0,
            }
        return out


class AudioDumpObserver:
    """Implements the SDK's IAudioFrameObserver shape (duck-typed so tests need no SDK)."""

    def __init__(self, dumper: WavDumper, sample_rate: int = SAMPLE_RATE):
        self.dumper, self.rate = dumper, sample_rate
        self.frames_seen = 0
        self.formats: set[tuple[int, int, int]] = set()

    def on_playback_audio_frame_before_mixing(self, agora_local_user, channelId, uid, frame, vad_result_state, vad):
        self.frames_seen += 1
        self.formats.add((frame.samples_per_sec, frame.channels, frame.bytes_per_sample))
        self.dumper.write(str(uid), bytes(frame.buffer))
        return 1

    def on_get_playback_audio_frame_param(self, agora_local_user):
        return None


def load_sdk() -> Any:
    """Import the Agora server SDK (Linux only) into a simple namespace; tests pass their own instead."""
    import agora.rtc.agora_base as base
    from agora.rtc.agora_service import AgoraService, AgoraServiceConfig
    from agora.rtc.audio_frame_observer import IAudioFrameObserver
    from agora.rtc.rtc_connection_observer import IRTCConnectionObserver
    from agora.rtc.video_frame_observer import IVideoFrameObserver

    class _Sdk:
        pass

    sdk = _Sdk()
    sdk.base, sdk.AgoraService, sdk.AgoraServiceConfig = base, AgoraService, AgoraServiceConfig
    sdk.IAudioFrameObserver, sdk.IRTCConnectionObserver = IAudioFrameObserver, IRTCConnectionObserver
    sdk.IVideoFrameObserver = IVideoFrameObserver
    return sdk


def run_capture(cfg: WorkerConfig, sdk: Any = None, log=print) -> dict[str, Any]:
    """Join, listen, dump WAVs. Returns a summary. `sdk` is injectable for tests."""
    if sdk is None:
        sdk = load_sdk()

    base = sdk.base
    dumper = WavDumper(cfg.out_dir, cfg.sample_rate)
    events: list[str] = []
    joined = threading.Event()
    users: set[str] = set()

    class ConnObs(sdk.IRTCConnectionObserver):
        def on_connected(self, conn, info, reason):
            events.append(f"connected reason={reason}")
            joined.set()

        def on_disconnected(self, conn, info, reason):
            events.append(f"disconnected reason={reason}")

        def on_connection_failure(self, conn, info, reason):
            events.append(f"failure reason={reason}")

        def on_user_joined(self, conn, user_id):
            users.add(str(user_id))
            events.append(f"user_joined {user_id}")

        def on_user_left(self, conn, user_id, reason):
            users.discard(str(user_id))
            events.append(f"user_left {user_id} reason={reason}")

    class AudioObs(AudioDumpObserver, sdk.IAudioFrameObserver):
        def on_get_playback_audio_frame_param(self, agora_local_user):
            return base.AudioParams(
                sample_rate=cfg.sample_rate, channels=1, mode=0, samples_per_call=cfg.sample_rate // 100
            )

    class UserObs:
        """Logs what the SDK says about remote audio, to see why no frames arrive."""

        def __getattr__(self, name):
            if name.startswith("on_"):

                def _log(*args, **kw):
                    if name in (
                        "on_user_audio_track_subscribed",
                        "on_user_audio_track_state_changed",
                        "on_audio_subscribe_state_changed",
                        "on_first_remote_audio_frame",
                        "on_first_remote_audio_decoded",
                        "on_active_speaker",
                        "on_user_info_updated",
                    ):
                        events.append(f"{name} {[a for a in args[1:] if isinstance(a, (int, str))]}")
                    return None

                return _log
            raise AttributeError(name)

    service = sdk.AgoraService()
    scfg = sdk.AgoraServiceConfig()
    scfg.appid = cfg.app_id
    scfg.enable_audio_processor = 1
    scfg.enable_audio_device = 0
    scfg.enable_video = 0
    scfg.log_path = str(cfg.out_dir / "agora_sdk.log")
    service.initialize(scfg)
    conn_cfg = base.RTCConnConfig(
        auto_subscribe_audio=1,
        auto_subscribe_video=0,
        client_role_type=base.ClientRoleType.CLIENT_ROLE_BROADCASTER,
        channel_profile=base.ChannelProfileType.CHANNEL_PROFILE_LIVE_BROADCASTING,
    )
    pub_cfg = base.RtcConnectionPublishConfig(is_publish_audio=False, is_publish_video=False)
    conn = service.create_rtc_connection(conn_cfg, pub_cfg)
    conn.register_observer(ConnObs())
    local_user = conn.get_local_user()
    try:
        conn.register_local_user_observer(UserObs())
    except Exception as e:  # diagnostics only
        log(f"local user observer problem: {type(e).__name__}")
    local_user.set_playback_audio_frame_before_mixing_parameters(1, cfg.sample_rate)
    obs = AudioObs(dumper, cfg.sample_rate)
    conn.register_audio_frame_observer(obs, 0, None)
    t0 = time.monotonic()
    ret = conn.connect(cfg.token, cfg.channel, cfg.uid)
    log(f"connect() returned {ret}")
    if joined.wait(10):
        try:
            sub = local_user.subscribe_all_audio()
            log(f"subscribe_all_audio() returned {sub}")
        except Exception as e:  # the SDK build may auto-subscribe; the call is a belt and braces
            log(f"subscribe_all_audio problem: {type(e).__name__}")
    else:
        log("not connected after 10 s")
    heard_since = None
    try:
        while time.monotonic() - t0 < cfg.max_seconds:
            time.sleep(0.2)
            if dumper.last_audio_at is not None:
                heard_since = heard_since or dumper.last_audio_at
                if time.monotonic() - dumper.last_audio_at > cfg.idle_exit_seconds:
                    break
    finally:
        try:
            conn.disconnect()
        except Exception as e:  # cleanup must not hide the result
            log(f"disconnect problem: {type(e).__name__}")
        stats = dumper.close()
        try:
            conn.release()
            service.release()
        except Exception as e:
            log(f"release problem: {type(e).__name__}")
    summary = {
        "joined": joined.is_set(),
        "events": events,
        "frames": obs.frames_seen,
        "formats(rate,ch,bytes)": sorted(obs.formats),
        "wavs": stats,
        "elapsed_s": round(time.monotonic() - t0, 1),
    }
    log(f"SUMMARY {summary}")
    return summary


def main() -> int:
    cfg = WorkerConfig.from_env()
    if cfg.mode == "bridge":
        from .bridge_worker import run_bridge

        summary = run_bridge(cfg)
        if summary.get("ojin_gave_up"):
            return OJIN_FAILED_EXIT  # lets the demo server tell the page why there is no avatar
    elif cfg.mode == "capture":
        run_capture(cfg)
    else:
        raise ValueError(f"unknown WORKER_MODE {cfg.mode!r}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
