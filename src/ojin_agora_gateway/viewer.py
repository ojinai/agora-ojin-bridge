"""Headless viewer (Linux, inside the Docker image): joins as a normal audience user, never publishes, saves a few PNG
snapshots per video uid, a WAV per audio uid, and a JSON summary (frame count, resolution, fps) to the out dir."""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from .av_record import AvRecorder
from .bridge_worker import make_conn_observer
from .media import i420_to_rgb, write_png
from .worker import AudioDumpObserver, WavDumper, WorkerConfig


class VideoStats:
    """Counts frames per uid and saves the first frame and then one every `snap_every_s`, at most `max_snaps`."""

    def __init__(self, out_dir: Path, snap_every_s: float = 3.0, max_snaps: int = 6, clock=time.monotonic):
        self.out_dir, self.every, self.max_snaps, self.clock = Path(out_dir), snap_every_s, max_snaps, clock
        self.uids: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def on_frame(self, uid: str, frame: Any) -> None:
        now = self.clock()
        with self._lock:
            st = self.uids.setdefault(
                uid, {"frames": 0, "first": now, "last": now, "w": 0, "h": 0, "snaps": 0, "next_snap": now}
            )
            st["frames"] += 1
            st["last"], st["w"], st["h"] = now, frame.width, frame.height
            if st["snaps"] >= self.max_snaps or now < st["next_snap"] or not frame.y_buffer:
                return
            st["snaps"] += 1
            st["next_snap"] = now + self.every
            n = st["snaps"]
        rgb = i420_to_rgb(
            frame.y_buffer, frame.u_buffer, frame.v_buffer, frame.width, frame.height,
            frame.y_stride, frame.u_stride, frame.v_stride,
        )  # fmt: skip
        self.out_dir.mkdir(parents=True, exist_ok=True)
        write_png(self.out_dir / f"viewer_video_uid{uid}_{n:02d}.png", rgb)

    def summary(self) -> dict[str, dict[str, Any]]:
        out = {}
        for uid, st in self.uids.items():
            span = st["last"] - st["first"]
            out[uid] = {
                "frames": st["frames"],
                "width": st["w"],
                "height": st["h"],
                "snapshots": st["snaps"],
                "duration_s": round(span, 2),
                "fps": round((st["frames"] - 1) / span, 2) if span > 0 else 0.0,
            }
        return out


def run_viewer(cfg: WorkerConfig, sdk: Any = None, log=print) -> dict[str, Any]:
    from .worker import load_sdk

    sdk = sdk or load_sdk()
    base = sdk.base
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    events: list[str] = []
    joined, users = threading.Event(), set()
    dumper = WavDumper(cfg.out_dir, cfg.sample_rate, prefix="viewer_audio")
    vstats = VideoStats(cfg.out_dir)
    # VIEWER_RECORD_UID (default "2") names the uid whose video and audio go into one playable MP4; "" turns it off.
    rec_uid = os.environ.get("VIEWER_RECORD_UID", "2")
    rec = (
        AvRecorder(cfg.out_dir, rec_uid, rec_uid, rate=cfg.sample_rate) if rec_uid and shutil.which("ffmpeg") else None
    )

    class AudioObs(AudioDumpObserver, sdk.IAudioFrameObserver):
        def on_playback_audio_frame_before_mixing(self, agora_local_user, channelId, uid, frame, vad_result_state, vad):
            if rec is not None:
                rec.on_audio(str(uid), bytes(frame.buffer))
            return super().on_playback_audio_frame_before_mixing(
                agora_local_user, channelId, uid, frame, vad_result_state, vad
            )

        def on_get_playback_audio_frame_param(self, agora_local_user):
            return base.AudioParams(
                sample_rate=cfg.sample_rate, channels=1, mode=0, samples_per_call=cfg.sample_rate // 100
            )

    class VideoObs(sdk.IVideoFrameObserver):
        def on_frame(self, channel_id, remote_uid, frame):
            vstats.on_frame(str(remote_uid), frame)
            if rec is not None:
                rec.on_video(str(remote_uid), frame)
            return 1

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
        auto_subscribe_video=1,
        client_role_type=base.ClientRoleType.CLIENT_ROLE_AUDIENCE,
        channel_profile=base.ChannelProfileType.CHANNEL_PROFILE_LIVE_BROADCASTING,
    )
    conn = service.create_rtc_connection(
        conn_cfg, base.RtcConnectionPublishConfig(is_publish_audio=False, is_publish_video=False)
    )
    conn.register_observer(make_conn_observer(sdk, events, joined, users))
    local_user = conn.get_local_user()
    local_user.set_playback_audio_frame_before_mixing_parameters(1, cfg.sample_rate)
    obs = AudioObs(dumper, cfg.sample_rate)
    conn.register_audio_frame_observer(obs, 0, None)
    conn.register_video_frame_observer(VideoObs())
    t0 = time.monotonic()
    log(f"connect() returned {conn.connect(cfg.token, cfg.channel, cfg.uid)}")
    if joined.wait(10):
        for name, call in (
            ("subscribe_all_audio", local_user.subscribe_all_audio),
            ("subscribe_all_video", lambda: local_user.subscribe_all_video(base.VideoSubscriptionOptions())),
        ):
            try:
                log(f"{name}() returned {call()}")
            except Exception as e:  # noqa: BLE001
                log(f"{name} problem: {type(e).__name__}")
    else:
        log("not connected after 10 s")
    try:
        while time.monotonic() - t0 < cfg.max_seconds:
            time.sleep(0.2)
    finally:
        for step in (conn.disconnect, conn.release, service.release):
            try:
                step()
            except Exception as e:  # noqa: BLE001
                log(f"{step.__qualname__} problem: {type(e).__name__}")
    av = rec.close() if rec is not None else None
    summary = {
        "av": av,
        "joined": joined.is_set(),
        "events": events,
        "video": vstats.summary(),
        "audio": dumper.close(),
        "audio_frames": obs.frames_seen,
        "elapsed_s": round(time.monotonic() - t0, 1),
    }
    (cfg.out_dir / "viewer_summary.json").write_text(json.dumps(summary, indent=2, default=str))
    log(f"SUMMARY {summary}")
    return summary


def main() -> int:
    run_viewer(WorkerConfig.from_env())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
