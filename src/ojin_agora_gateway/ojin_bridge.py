"""Bridge PCM to an Ojin avatar session (via the `ojin` SDK STV client) and collect what comes back.

M2: feed a 16 kHz mono s16 clip, collect paced video frames (RGB) and the paced audio the avatar plays, write an mp4.
`client_factory` is injectable so tests need neither network nor the SDK.
"""

from __future__ import annotations

import asyncio
import time
import wave
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_WS_URL = "wss://models.ojin.ai/realtime"
FPS = 25
MAX_SESSION_S = 30.0  # credit guard, enforced by the caller of render()


@dataclass
class RenderResult:
    frames: list[bytes] = field(default_factory=list)  # RGB24, speech frames only
    width: int = 0
    height: int = 0
    audio_pcm: bytearray = field(default_factory=bytearray)
    audio_rate: int = 16000
    first_frame_delay_s: float | None = None  # from sending audio to the first speech frame
    session_ready_s: float | None = None  # from connect to SESSION_READY
    error: str = ""
    wall_s: float = 0.0


async def render(
    pcm: bytes,
    rate: int,
    *,
    api_key: str,
    config_id: str,
    ws_url: str = DEFAULT_WS_URL,
    client_factory: Callable[..., Any] | None = None,
    max_wait_s: float = MAX_SESSION_S,
) -> RenderResult:
    from ojin.stv import QueueOutput, STVAudioFrame, STVEvent, STVVideoFrame

    if client_factory is None:
        from ojin.stv import OjinSTVClient as client_factory  # noqa: N813
    seconds = len(pcm) / (rate * 2)
    if seconds + 5 > max_wait_s:
        raise ValueError(f"clip of {seconds:.1f}s exceeds the {max_wait_s:.0f}s session cap")
    res = RenderResult()
    ready, done = asyncio.Event(), asyncio.Event()
    t0 = time.monotonic()

    def on_error(message: str = "", **_: object) -> None:
        res.error = str(message)
        ready.set()
        done.set()

    def on_ready(**_: object) -> None:
        res.session_ready_s = time.monotonic() - t0
        ready.set()

    client = client_factory(api_key=api_key, config_id=config_id, ws_url=ws_url, output=QueueOutput(max_video=10**9))
    client.add_listener(STVEvent.SESSION_READY, on_ready)
    client.add_listener(STVEvent.BOT_STOPPED_SPEAKING, lambda **_: done.set())
    client.add_listener(STVEvent.ERROR, on_error)
    await client.start()
    sent_at = None
    consumer = None
    try:
        await asyncio.wait_for(ready.wait(), timeout=30)
        if res.error:
            return res
        sent_at = time.monotonic()
        await client.say(pcm, sample_rate=rate, num_channels=1)

        async def consume() -> None:
            async for frame in client.output_stream():
                if isinstance(frame, STVVideoFrame) and frame.rgb is not None and frame.frame_type != 0:
                    if res.first_frame_delay_s is None:
                        res.first_frame_delay_s = time.monotonic() - sent_at
                    res.width, res.height = frame.width, frame.height
                    res.frames.append(frame.rgb)
                elif isinstance(frame, STVAudioFrame):
                    res.audio_rate = frame.sample_rate
                    res.audio_pcm += frame.pcm

        consumer = asyncio.create_task(consume())
        try:
            await asyncio.wait_for(done.wait(), timeout=min(seconds + 20, max_wait_s))
        except TimeoutError:
            res.error = res.error or "no end-of-speech event in time (finalised what was received)"
        await asyncio.sleep(0.5)
    finally:
        if consumer:
            consumer.cancel()
        await client.close()
        res.wall_s = time.monotonic() - t0
    return res


def write_wav(path: Path, pcm: bytes, rate: int) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)


def write_mp4(res: RenderResult, out: Path, wav: Path) -> None:
    import imageio_ffmpeg

    wr = imageio_ffmpeg.write_frames(
        str(out), (res.width, res.height), fps=FPS, pix_fmt_in="rgb24",
        audio_path=str(wav), audio_codec="aac", output_params=["-shortest"],
    )  # fmt: skip
    wr.send(None)
    for f in res.frames:
        wr.send(f)
    wr.close()


def probe_mp4(path: Path) -> dict[str, Any]:
    import cv2

    cap = cv2.VideoCapture(str(path))
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    fps = cap.get(cv2.CAP_PROP_FPS)
    info = {
        "frames": n,
        "width": int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)),
        "height": int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)),
        "fps": round(fps, 2),
        "duration_s": round(n / fps, 2) if fps else 0,
    }
    cap.release()
    return info
