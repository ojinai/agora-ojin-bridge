"""Record a short playable MP4 (video uid + audio uid) from the viewer, with per-frame arrival times.

Video frames are piped to ffmpeg on a constant 25 fps grid laid over the wall clock (gaps repeat the last frame, bursts
drop the early frame), so playback timing follows what the viewer really received. Audio chunks are laid on the same
clock (silence is inserted for gaps). Both start at the first video frame. The audio/video offset is estimated by
cross-correlating the audio loudness with the frame-to-frame video motion. It is an estimate, not a measurement of
glass-to-glass latency: arrival times at the viewer include the SDK's jitter buffers.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
import wave
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np

from .media import _plane


def pack_i420(frame: Any) -> tuple[bytes, np.ndarray]:
    """Tightly packed I420 bytes for ffmpeg, plus a small luma thumbnail used for the motion measure."""
    w, h = frame.width, frame.height
    ys, us, vs = frame.y_stride or w, frame.u_stride or w // 2, frame.v_stride or w // 2
    cw, ch = (w + 1) // 2, (h + 1) // 2
    y = _plane(frame.y_buffer, ys, h, w)
    u = _plane(frame.u_buffer, us, ch, cw)
    v = _plane(frame.v_buffer, vs, ch, cw)
    packed = y.tobytes() + u.tobytes() + v.tobytes()
    return packed, y[::8, ::8].astype(np.int16)


def build_audio_timeline(
    chunks: list[tuple[float, bytes]], origin: float, rate: int, gap_s: float = 0.05
) -> tuple[bytes, float]:
    """Lay (arrival_time, pcm16) chunks on the clock starting at `origin`. Arrival is when the chunk ended.
    Returns (pcm, total_silence_inserted_s). Samples before `origin` are dropped."""
    out = bytearray()
    pos = 0  # samples written
    silence = 0
    for t_end, pcm in chunks:
        n = len(pcm) // 2
        if not n:
            continue
        start = round((t_end - origin) * rate) - n
        if start < 0:  # begins before the origin: trim the head
            cut = min(-start, n)
            pcm, n, start = pcm[cut * 2 :], n - cut, 0
            if not n:
                continue
        if start > pos + gap_s * rate:
            out += bytes((start - pos) * 2)
            silence += start - pos
            pos = start
        out += pcm[: n * 2]
        pos += n
    return bytes(out), silence / rate


def audio_envelope(pcm: bytes, rate: int, fps: int, n_bins: int) -> np.ndarray:
    a = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype=np.int16).astype(np.float64)
    per = rate // fps
    env = np.zeros(n_bins)
    for i in range(min(n_bins, len(a) // per)):
        seg = a[i * per : (i + 1) * per]
        env[i] = float(np.sqrt(np.mean(seg * seg)))
    return env


def estimate_av_offset(
    audio_env: np.ndarray, motion: np.ndarray, fps: int, max_lag_s: float = 1.0
) -> dict[str, float | None]:
    """Lag (ms) at which video motion best matches audio loudness. Positive: video is LATE relative to audio."""
    n = min(len(audio_env), len(motion))
    if n < fps * 2 or audio_env[:n].std() < 1e-6 or motion[:n].std() < 1e-6:
        return {"offset_ms": None, "correlation": None}
    a = audio_env[:n] - audio_env[:n].mean()
    m = motion[:n] - motion[:n].mean()
    best_lag, best = 0, -2.0
    denom = float(np.linalg.norm(a) * np.linalg.norm(m))
    for lag in range(-int(max_lag_s * fps), int(max_lag_s * fps) + 1):
        if lag >= 0:
            c = float(np.dot(a[: n - lag], m[lag:]))
        else:
            c = float(np.dot(a[-lag:], m[: n + lag]))
        c /= denom
        if c > best:
            best, best_lag = c, lag
    return {"offset_ms": round(best_lag * 1000 / fps, 1), "correlation": round(best, 3)}


class AvRecorder:
    def __init__(
        self,
        out_dir: Path,
        video_uid: str = "2",
        audio_uid: str = "2",
        *,
        fps: int = 25,
        rate: int = 16000,
        clock: Callable[[], float] = time.monotonic,
        popen: Callable[..., Any] = subprocess.Popen,
        run: Callable[..., Any] = subprocess.run,
        ffmpeg: str = "ffmpeg",
    ):
        self.out_dir, self.vuid, self.auid, self.fps, self.rate = Path(out_dir), video_uid, audio_uid, fps, rate
        self.clock, self._popen, self._run, self.ffmpeg = clock, popen, run, ffmpeg
        self._lock = threading.Lock()
        self._proc: Any = None
        self._size: tuple[int, int] | None = None
        self._t0: float | None = None
        self._next_idx = 0
        self._last: bytes | None = None
        self._prev_luma: np.ndarray | None = None
        self.frames: list[tuple[float, int, float]] = []  # (t_rel_s, grid_idx, motion)
        self.audio: list[tuple[float, bytes]] = []  # (arrival_abs_s, pcm)
        self.dropped = self.size_mismatch = 0
        self.error = ""
        self.video_path = self.out_dir / f"viewer_video_only_uid{self.vuid}.mp4"

    def on_video(self, uid: str, frame: Any) -> None:
        if uid != self.vuid or not frame.y_buffer:
            return
        now = self.clock()
        packed, luma = pack_i420(frame)
        with self._lock:
            if self.error:
                return
            if self._proc is None:
                self.out_dir.mkdir(parents=True, exist_ok=True)
                self._size, self._t0 = (frame.width, frame.height), now
                self._proc = self._popen(
                    [self.ffmpeg, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "yuv420p",
                     "-s", f"{frame.width}x{frame.height}", "-framerate", str(self.fps), "-i", "-",
                     "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(self.video_path)],
                    stdin=subprocess.PIPE,
                )  # fmt: skip
            if (frame.width, frame.height) != self._size:
                self.size_mismatch += 1
                return
            idx = round((now - self._t0) * self.fps)
            if idx < self._next_idx:
                self.dropped += 1
                return
            motion = 0.0 if self._prev_luma is None else float(np.abs(luma - self._prev_luma).mean())
            self._prev_luma = luma
            try:
                while self._next_idx < idx and self._last is not None:  # gap: hold the previous frame
                    self._proc.stdin.write(self._last)
                    self._next_idx += 1
                self._proc.stdin.write(packed)
            except (BrokenPipeError, OSError) as e:
                self.error = f"ffmpeg pipe: {type(e).__name__}"
                return
            self._next_idx = idx + 1
            self._last = packed
            self.frames.append((round(now - self._t0, 4), idx, round(motion, 3)))

    def on_audio(self, uid: str, pcm: bytes) -> None:
        if uid == self.auid and pcm:
            with self._lock:
                self.audio.append((self.clock(), pcm))

    def close(self) -> dict[str, Any]:
        """Finish ffmpeg, mux the MP4 and write the timestamp file. Returns a summary dict."""
        with self._lock:
            proc, self._proc = self._proc, None
        info: dict[str, Any] = {"frames": len(self.frames), "dropped": self.dropped, "error": self.error}
        if proc is not None:
            try:
                proc.stdin.close()
                proc.wait(timeout=30)
            except Exception as e:  # noqa: BLE001
                self.error = info["error"] = f"ffmpeg close: {type(e).__name__}"
        origin = self._t0 if self._t0 is not None else (self.audio[0][0] if self.audio else 0.0)
        pcm, silence_s = build_audio_timeline(self.audio, origin, self.rate)
        info["audio_s"], info["audio_silence_inserted_s"] = round(len(pcm) / 2 / self.rate, 2), round(silence_s, 2)
        wav = self.out_dir / f"viewer_av_audio_uid{self.auid}.wav"
        if pcm:
            self.out_dir.mkdir(parents=True, exist_ok=True)
            with wave.open(str(wav), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(self.rate)
                w.writeframes(pcm)
        mp4 = self.out_dir / f"viewer_uid{self.vuid}.mp4"
        if self.frames and pcm and not self.error:
            r = self._run(
                [self.ffmpeg, "-y", "-loglevel", "error", "-i", str(self.video_path), "-i", str(wav),
                 "-c:v", "copy", "-c:a", "aac", str(mp4)],
                capture_output=True,
            )  # fmt: skip
            info["mp4"] = str(mp4) if getattr(r, "returncode", 1) == 0 else None
        elif self.frames and not self.error:
            info["mp4"] = str(self.video_path)  # video only
        else:
            info["mp4"] = None
        info["video_first_t"] = 0.0 if self.frames else None
        speech = [t for t, p in self.audio if _rms(p) > 200]
        info["audio_first_speech_t"] = round(speech[0] - origin, 3) if speech else None
        if self.frames:
            n = self._next_idx
            motion = np.zeros(n)
            for _t, idx, m in self.frames:
                motion[idx] = m
            span = max(self.frames[-1][0], 1e-6)
            info["fps"] = round((len(self.frames) - 1) / span, 2) if len(self.frames) > 1 else 0.0
            env = audio_envelope(pcm, self.rate, self.fps, n)
            info.update(estimate_av_offset(env, motion, self.fps))
            moving = [t for t, _i, m in self.frames if m > 2.0]
            info["video_first_motion_t"] = moving[0] if moving else None
        self.out_dir.mkdir(parents=True, exist_ok=True)
        (self.out_dir / "viewer_av_timestamps.json").write_text(
            json.dumps(
                {
                    "origin": "first video frame; seconds on the viewer's monotonic clock",
                    "video_frames": [{"t": t, "grid_idx": i, "motion": m} for t, i, m in self.frames],
                    "audio_chunks": [
                        {"t_end": round(t - origin, 4), "samples": len(p) // 2, "rms": round(_rms(p), 1)}
                        for t, p in self.audio
                    ],
                    "summary": info,
                }
            )
        )
        return info


def _rms(pcm: bytes) -> float:
    a = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype=np.int16).astype(np.float64)
    return float(np.sqrt(np.mean(a * a))) if len(a) else 0.0
