"""No-vendor bridge worker (Linux, inside the Docker image). WORKER_MODE=bridge.

Joins the channel under its own uid, subscribes to the agent's audio (uid WORKER_AGENT_UID, 16 kHz mono s16),
forwards it to an Ojin avatar session, and publishes the avatar video (I420 via the custom YUV sender) and audio
(PCM sender) into the same channel. Keys come from the process env by name (OJIN_API_KEY) and are never logged.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from typing import Any

from .barge_in import BargeInConfig, BargeInDetector
from .bridge import BridgePump
from .media import prepare_rgb, rgb_to_i420
from .worker import AudioDumpObserver, WavDumper, WorkerConfig


class AgoraSink:
    """Pushes Ojin output into the Agora connection. `base` is `agora.rtc.agora_base` (injectable)."""

    def __init__(self, conn: Any, base: Any, cfg: WorkerConfig, log=print, clock=time.monotonic):
        self.conn, self.base, self.cfg, self.log, self.clock = conn, base, cfg, log, clock
        self._delayed: deque[tuple[float, bytes, int]] = deque()
        self.dims: tuple[int, int] | None = None
        self.video_published = False
        self.audio_published = False
        self.video_sent = self.audio_sent = 0
        self.push_errors: dict[str, int] = {}
        self._t0 = clock()

    def _note(self, what: str, ret: int) -> None:
        if ret != 0:
            n = self.push_errors[what] = self.push_errors.get(what, 0) + 1
            if n <= 3:
                self.log(f"push {what} returned {ret}")

    def video(self, rgb: bytes, width: int, height: int) -> None:
        arr, w, h = prepare_rgb(rgb, width, height, self.cfg.video_downscale)
        if self.dims is None:
            self.dims = (w, h)
            cfg = self.base.VideoEncoderConfiguration(
                dimensions=self.base.VideoDimensions(width=w, height=h), frame_rate=self.cfg.video_fps
            )
            self.log(f"video {width}x{height} -> publishing {w}x{h}@{self.cfg.video_fps}; encoder cfg ret "
                     f"{self.conn.set_video_encoder_configuration(cfg)}")  # fmt: skip
            self.log(f"publish_video ret {self.conn.publish_video()}")
            self.video_published = True
            self._publish_audio_once()  # before the first speech: the subscriber must not miss the first word
        elif (w, h) != self.dims:
            return  # the SDK encoder was configured for the first size; drop odd frames
        frame = self.base.ExternalVideoFrame(
            type=1,  # VIDEO_BUFFER_RAW_DATA
            format=1,  # VIDEO_PIXEL_I420
            buffer=rgb_to_i420(arr),
            stride=w,
            height=h,
            timestamp=int((self.clock() - self._t0) * 1000),
        )
        self._note("video", self.conn.push_video_frame(frame))
        self.video_sent += 1
        self.flush()

    def clear(self) -> int:
        """Barge-in: forget delayed audio that was not pushed yet; returns its length in ms."""
        ms = sum(len(pcm) / (rate * 2) * 1000 for _, pcm, rate in self._delayed)
        self._delayed.clear()
        return round(ms)

    def audio(self, pcm: bytes, rate: int) -> None:
        if not self.cfg.publish_audio:
            return
        delay_s = max(self.cfg.audio_delay_ms, 0) / 1000
        if delay_s:
            self._delayed.append((self.clock() + delay_s, pcm, rate))
            self.flush()
        else:
            self._push_audio(pcm, rate)

    def flush(self, everything: bool = False) -> None:
        """Push delayed audio that is due (all of it if `everything`). Called per frame and by the driver."""
        while self._delayed and (everything or self._delayed[0][0] <= self.clock()):
            _, pcm, rate = self._delayed.popleft()
            self._push_audio(pcm, rate)

    def _publish_audio_once(self) -> None:
        if self.cfg.publish_audio and not self.audio_published:
            self.log(f"publish_audio ret {self.conn.publish_audio()}")
            self.audio_published = True

    def _push_audio(self, pcm: bytes, rate: int) -> None:
        self._publish_audio_once()
        self._note("audio", self.conn.push_audio_pcm_data(bytearray(pcm), rate, 1))
        self.audio_sent += 1


def make_conn_observer(sdk: Any, events: list[str], joined: threading.Event, users: set[str]):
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

    return ConnObs()


def stamped(out=print, now=time.time):
    """Log lines prefixed with the UTC wall time (HH:MM:SS.mmm), to line them up with the agent and the client."""

    def log(msg: str) -> None:
        t = now()
        out(f"{time.strftime('%H:%M:%S', time.gmtime(t))}.{int(t * 1000) % 1000:03d} {msg}")

    return log


def run_bridge(cfg: WorkerConfig, sdk: Any = None, client_factory=None, log=None) -> dict[str, Any]:
    from .worker import load_sdk

    log = log or stamped()
    sdk = sdk or load_sdk()
    base = sdk.base
    face_id = cfg.ojin_face_config_id
    if not face_id or (client_factory is None and not cfg.ojin_api_key):
        raise ValueError(
            "bridge mode needs OJIN_API_KEY and OJIN_FACE_CONFIG_ID in the env "
            "(create a face in the Ojin dashboard, https://ojin.ai/dashboard, and use its config id)"
        )
    if client_factory is None:
        from ojin.stv import OjinSTVClient, QueueOutput

        def client_factory():  # noqa: F811
            return OjinSTVClient(
                api_key=cfg.ojin_api_key,
                config_id=face_id,
                ws_url=cfg.ojin_ws_url,
                output=QueueOutput(max_video=cfg.video_fps * 2),
            )

    events: list[str] = []
    joined, users = threading.Event(), set()
    loop = asyncio.new_event_loop()
    holder: dict[str, Any] = {}
    dumper = WavDumper(cfg.out_dir, cfg.sample_rate, prefix="bridge_in_audio")

    class AudioObs(AudioDumpObserver, sdk.IAudioFrameObserver):
        """Agent audio (only the agent uid) goes to the pump; a copy to WAV for evidence."""

        def on_playback_audio_frame_before_mixing(self, agora_local_user, channelId, uid, frame, vad_result_state, vad):
            if str(uid) == cfg.agent_uid:
                pcm = bytes(frame.buffer)
                super().on_playback_audio_frame_before_mixing(
                    agora_local_user, channelId, uid, frame, vad_result_state, vad
                )
                pump = holder.get("pump")
                if pump is not None:
                    loop.call_soon_threadsafe(pump.feed, pcm)
            else:
                # Any other remote uid (the user): only its energy is used (barge-in, early open); nothing is stored.
                pump = holder.get("pump")
                if pump is not None:
                    loop.call_soon_threadsafe(pump.feed_user, bytes(frame.buffer))
            return 1

        def on_get_playback_audio_frame_param(self, agora_local_user):
            return base.AudioParams(
                sample_rate=cfg.sample_rate, channels=1, mode=0, samples_per_call=cfg.sample_rate // 100
            )

    service = sdk.AgoraService()
    scfg = sdk.AgoraServiceConfig()
    scfg.appid = cfg.app_id
    scfg.enable_audio_processor = 1
    scfg.enable_audio_device = 0
    scfg.enable_video = 1
    scfg.log_path = str(cfg.out_dir / "agora_sdk.log")
    service.initialize(scfg)
    conn_cfg = base.RTCConnConfig(
        auto_subscribe_audio=1,
        auto_subscribe_video=0,
        client_role_type=base.ClientRoleType.CLIENT_ROLE_BROADCASTER,
        channel_profile=base.ChannelProfileType.CHANNEL_PROFILE_LIVE_BROADCASTING,
    )
    # Tracks are created here; they are published later (video on the first Ojin frame, audio on the first audio).
    pub_cfg = base.RtcConnectionPublishConfig(
        is_publish_audio=cfg.publish_audio,
        is_publish_video=True,
        audio_publish_type=base.AudioPublishType.AUDIO_PUBLISH_TYPE_PCM,
        video_publish_type=base.VideoPublishType.VIDEO_PUBLISH_TYPE_YUV,
        audio_scenario=base.AudioScenarioType.AUDIO_SCENARIO_DEFAULT,
    )
    conn = service.create_rtc_connection(conn_cfg, pub_cfg)
    conn.register_observer(make_conn_observer(sdk, events, joined, users))
    local_user = conn.get_local_user()
    local_user.set_playback_audio_frame_before_mixing_parameters(1, cfg.sample_rate)
    obs = AudioObs(dumper, cfg.sample_rate)
    conn.register_audio_frame_observer(obs, 0, None)
    sink = AgoraSink(conn, base, cfg, log)
    detector = BargeInDetector(BargeInConfig.from_worker(cfg)) if cfg.barge_in else None
    pump = BridgePump(client_factory, sink, rate=cfg.sample_rate, pacer=None, log=log, barge_in=detector)
    t0 = time.monotonic()
    log(f"connect() returned {conn.connect(cfg.token, cfg.channel, cfg.uid)}")
    if not joined.wait(10):
        log("not connected after 10 s")
    else:
        try:
            log(f"subscribe_all_audio() returned {local_user.subscribe_all_audio()}")
        except Exception as e:  # noqa: BLE001
            log(f"subscribe_all_audio problem: {type(e).__name__}")

    async def drive() -> None:
        await pump.start()  # the Ojin session is NOT opened here: it opens on a real user or the first agent audio
        holder["pump"] = pump
        log("BRIDGE_LISTENING joined; the ojin session opens when a client joins or the agent first speaks")
        agent_seen = ready_logged = client_seen = False
        holder["gave_up"] = False
        while time.monotonic() - t0 < cfg.max_seconds:
            await asyncio.sleep(0.2)
            sink.flush()
            if pump.gave_up:
                log(f"giving up: ojin session never became ready ({pump.error})")
                holder["gave_up"] = True
                break
            if not client_seen and users - {cfg.agent_uid, cfg.uid}:
                client_seen = True  # one-shot: later drops (idle, stale) reopen on the next agent turn instead
                pump.request_open("client joined")
            if pump.ready.is_set() and not ready_logged:
                ready_logged = True
                # Informational: the avatar can render from now on. Agent speech before this is buffered, not lost.
                log("BRIDGE_READY ojin session ready")
            agent_seen = agent_seen or cfg.agent_uid in users
            if agent_seen and cfg.agent_uid not in users:
                log("agent left the channel; draining then stopping")
                await asyncio.sleep(4)
                break
        await pump.close()
        sink.flush(everything=True)

    try:
        loop.run_until_complete(drive())
    finally:
        for step in (conn.disconnect, dumper.close, conn.release, service.release):
            try:
                step()
            except Exception as e:  # noqa: BLE001  cleanup must not hide the result
                log(f"{step.__qualname__} problem: {type(e).__name__}")
        loop.close()
    summary = {
        "joined": joined.is_set(),
        "events": events,
        "agent_frames": obs.frames_seen,
        "turns": pump.turns,
        "ojin_error": pump.error,
        "ojin_gave_up": holder.get("gave_up", False),
        "ojin_opens": pump.opens,
        "ojin_stale": pump.stale_count,
        "held_audio_dropped_s": round(pump.held_dropped_bytes / (cfg.sample_rate * 2), 1),
        "interruptions": pump.interruptions,
        "barge_dropped_audio_ms": round(
            pump.barge_dropped_bytes / (cfg.sample_rate * 2) * 1000 + pump.barge_dropped_ojin_ms
        ),
        "barge_dropped_frames": pump.barge_dropped_frames,
        "barge_cancel_errors": pump.cancel_errors,
        "video_frames_published": sink.video_sent,
        "video_dims": sink.dims,
        "audio_chunks_published": sink.audio_sent,
        "push_errors": sink.push_errors,
        "elapsed_s": round(time.monotonic() - t0, 1),
    }
    log(f"SUMMARY {summary}")
    return summary
