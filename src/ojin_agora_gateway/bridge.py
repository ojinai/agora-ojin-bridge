"""The no-vendor bridge core: agent PCM in, Ojin avatar frames out, to a sink (the Agora publisher in production).

No SDK imports here. `client_factory` builds the Ojin STV client (the real `ojin.stv.OjinSTVClient` in production,
a fake in tests); `sink` receives `video(rgb, w, h)` and `audio(pcm, rate)` calls.

Turns: the agent's audio arrives as a continuous stream of small frames. A turn opens on the first loud frame after
silence and closes after `silence_end_s` without loud audio (by sample count, or by wall clock when frames stop
arriving).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any, Protocol

from .barge_in import BargeInDetector
from .worker import rms_s16


class Sink(Protocol):
    def video(self, rgb: bytes, width: int, height: int) -> None: ...
    def audio(self, pcm: bytes, rate: int) -> None: ...

    # Optional: `clear() -> int` drops audio the sink still holds back and returns its length in ms (barge-in).


class Pacer:
    """Keeps video at or below `fps` in real time. Late frames go out at once; if we fall far behind, the schedule
    resets instead of bursting. Clock and sleep are injectable."""

    def __init__(self, fps: float = 25.0, *, max_lag_s: float = 0.5, clock=time.monotonic, sleep=asyncio.sleep):
        self.period, self.max_lag, self.clock, self.sleep = 1.0 / fps, max_lag_s, clock, sleep
        self._next: float | None = None

    async def wait(self) -> None:
        now = self.clock()
        if self._next is None or now - self._next > self.max_lag:
            self._next = now
        elif self._next > now:
            await self.sleep(self._next - now)
        self._next += self.period


def chunk_for_sdk(buf: bytearray, rate: int, final: bool = False) -> list[bytes]:
    """Split buffered PCM (mono s16) into pieces whose length is a whole number of 10 ms (the SDK needs whole ms; 10 ms
    is its native tick). Leftover stays in `buf` unless `final`, when it is zero-padded to a whole 10 ms."""
    step = rate // 100 * 2
    if step <= 0:
        raise ValueError(f"unsupported sample rate {rate}")
    out = []
    while len(buf) >= step:
        out.append(bytes(buf[:step]))
        del buf[:step]
    if final and buf:
        out.append(bytes(buf) + b"\x00" * (step - len(buf)))
        buf.clear()
    return out


class BridgePump:
    """Agent PCM in, Ojin frames out. The Ojin session is opened lazily (`request_open`, or the first loud agent
    frame) because idle sessions go stale when no audio arrives within roughly 30-45 s of opening. Agent audio that
    arrives before the session is ready is held (at most `hold_max_s`, oldest dropped) and fed once ready, so a
    greeting is delayed, not lost. A supervisor task turns "never ready", "no video after audio" (stale), a dead
    output stream and long idleness into a logged error and a closed session; the next turn opens a fresh one."""

    def __init__(
        self,
        client_factory: Callable[..., Any],
        sink: Sink,
        *,
        rate: int = 16000,
        silence_end_s: float = 0.8,
        loud_rms: float = 200.0,
        feed_ms: int = 40,
        pacer: Pacer | None = None,
        log: Callable[[str], None] = print,
        hold_max_s: float = 45.0,
        ready_timeout_s: float = 45.0,
        stale_s: float = 10.0,
        idle_recycle_s: float = 25.0,
        tick_s: float = 0.25,
        clock: Callable[[], float] = time.monotonic,
        barge_in: BargeInDetector | None = None,
        settle_s: float = 1.0,
        busy_tail_s: float = 3.0,
        pts_clock: Callable[[], int] = time.monotonic_ns,
        user_open_rms: float = 500.0,
        user_open_ms: float = 400.0,
    ):
        self.factory, self.sink, self.rate = client_factory, sink, rate
        self.silence_end_s, self.loud_rms, self.log = silence_end_s, loud_rms, log
        self.feed_bytes = rate * feed_ms // 1000 * 2
        self.pacer = pacer or Pacer()
        self.hold_max_bytes = int(hold_max_s * rate * 2)
        self.ready_timeout_s, self.stale_s, self.idle_recycle_s = ready_timeout_s, stale_s, idle_recycle_s
        self.tick_s, self.clock = tick_s, clock
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.client: Any = None
        self.error = ""  # last problem; shown as ojin_error in the worker SUMMARY
        self.ready = asyncio.Event()
        self.ever_ready = False
        self.turns = 0
        self.video_frames = self.audio_chunks = 0
        self.opens = self.stale_count = self.held_dropped_bytes = 0
        self._tasks: list[asyncio.Task] = []
        self._consumer: asyncio.Task | None = None
        self._opening: asyncio.Task | None = None
        self._audio_buf = bytearray()
        self._held: list[bytes] = []
        self._held_bytes = 0
        self._dead = ""  # set by callbacks; the supervisor drops the session
        self._open_at = 0.0
        self._last_sent = 0.0
        self._unanswered_since: float | None = None
        self._in_turn = False
        self._quiet_samples = 0
        self._pending = bytearray()
        # Barge-in state. `barge_in` None = feature off. `pts_clock` must be the clock the Ojin client stamps frames
        # with (time.monotonic_ns: STVVideoFrame.pts is time.monotonic() in ns).
        self.barge_in, self.settle_s, self.busy_tail_s, self.pts_clock = barge_in, settle_s, busy_tail_s, pts_clock
        self.user_open_rms, self.user_open_ms = user_open_rms, user_open_ms
        self._user_loud_ms = self._user_quiet_ms = 0.0  # loud user audio in a run; opens the session ahead of the reply
        self.interruptions = self.cancel_errors = 0
        self.barge_dropped_bytes = 0  # agent audio (16 kHz mono s16 bytes) never rendered
        self.barge_dropped_ojin_ms = 0.0  # Ojin audio dropped on our side after the cancel
        self.barge_dropped_frames = 0
        self._epoch = 0  # bumped on every interruption; in-flight work from an older epoch stops
        self.agent_quiet_s = barge_in.cfg.agent_quiet_ms / 1000 if barge_in is not None else 0.2
        self._agent_loud_at = float("-inf")
        self._muted = False  # agent audio is dropped until the agent has been quiet for a while
        self._interrupting = False
        self._cut_pts: int | None = None
        self._cut_seen = asyncio.Event()
        self._speaking = False  # Ojin says the avatar is speaking (BOT_STARTED/STOPPED_SPEAKING)
        self._fed_ms = 0.0  # speech sent to the current Ojin client, in ms
        self._interrupt_task: asyncio.Task | None = None

    def feed(self, pcm: bytes) -> None:
        """Thread-safe only via loop.call_soon_threadsafe; call this from the loop thread."""
        now = self.clock()
        loud = rms_s16(pcm) >= self.loud_rms
        if self._muted:
            # Rest of an interrupted utterance: drop it. A loud frame after a quiet gap is a new utterance.
            if loud and now - self._agent_loud_at >= self.agent_quiet_s:
                self._muted = False
            else:
                if loud:
                    self._agent_loud_at = now
                self.barge_dropped_bytes += len(pcm)
                return
        if loud:
            self._agent_loud_at = now
            if self.barge_in is not None:
                self.barge_in.agent_loud(now)
        self.queue.put_nowait(pcm)

    def feed_user(self, pcm: bytes) -> None:
        """The user's audio (any non-agent uid), same thread rules as `feed`. Used for barge-in detection and to open
        the Ojin session while the user is still talking: the agent needs a few seconds to answer, so the avatar is
        ready sooner after an idle recycle (the reopen takes 5 to 15 s)."""
        now = self.clock()
        rms, ms = rms_s16(pcm), len(pcm) / 2 / self.rate * 1000
        if rms >= self.user_open_rms:
            self._user_loud_ms += ms
            self._user_quiet_ms = 0.0
            if self._user_loud_ms >= self.user_open_ms and self.client is None and self._opening is None:
                self.request_open("user speech")
        else:  # speech has dips between words: only a real pause (300 ms) ends the run
            self._user_quiet_ms += ms
            if self._user_quiet_ms >= 300:
                if self._user_loud_ms >= self.user_open_ms:  # evidence that the user's audio reached the channel
                    self.log(f"user speech {self._user_loud_ms / 1000:.1f} s")
                self._user_loud_ms = 0.0
        if self.barge_in is None:
            return
        self.barge_in.user_frame(rms, ms, now)
        self._check_barge(now)

    def _played_ms(self) -> float | None:
        v = getattr(self.client, "played_audio_ms", None)
        return float(v) if isinstance(v, (int, float)) else None

    def outstanding_ms(self) -> float:
        """Speech fed to Ojin that has not been played yet (0 when unknown)."""
        played = self._played_ms()
        return max(0.0, self._fed_ms - played) if played is not None else 0.0

    def avatar_busy(self, now: float) -> bool:
        if self.client is None or not self.ready.is_set():
            return False
        if self._in_turn or self._speaking:
            return True
        return self.outstanding_ms() > 100 and now - self._last_sent < self.busy_tail_s

    def _check_barge(self, now: float) -> None:
        if self.barge_in is None or self._interrupting:
            return
        reason = self.barge_in.check(now, self.avatar_busy(now), self.outstanding_ms())
        if reason:
            self._interrupting = True  # set now so a second frame cannot start a second interruption
            self._interrupt_task = asyncio.create_task(self.interrupt(reason))

    async def interrupt(self, reason: str = "manual") -> None:
        """Barge-in: cancel the Ojin utterance and drop everything of it that is queued or in flight.

        Never raises. If the Ojin cancel fails, the session is closed (the next turn opens a fresh one) so that no
        stale speech can play. One log line: `barge_in reason=... dropped_audio_ms=... dropped_frames=...`."""
        self._interrupting = True
        try:
            self._epoch += 1
            self._muted = True
            now = self.clock()
            self._agent_loud_at = now  # quiet is measured from the interruption
            if self.barge_in is not None:
                self.barge_in.agent_loud(now)
                self.barge_in.reset()
            dropped = self._drain_agent_audio()
            frames0, ojin_ms0 = self.barge_dropped_frames, self.barge_dropped_ojin_ms
            clear = getattr(self.sink, "clear", None)
            sink_ms = clear() if callable(clear) else 0
            cancel = "none"
            client = self.client
            if client is not None and self.ready.is_set():
                try:
                    cancel = "sent" if await client.interrupt() else "noop"
                except Exception as e:  # noqa: BLE001
                    cancel = "error"
                    self.cancel_errors += 1
                    self.error = f"ojin cancel failed: {type(e).__name__}"
                    self.log(self.error)
                    await self._drop("cancel failed")
                if self.client is client:
                    self._cut_pts = self.pts_clock()
                    self._cut_seen.clear()
            self._reset_turn_state()
            if cancel in ("sent", "noop") and self.client is client:
                try:
                    await asyncio.wait_for(self._cut_seen.wait(), self.settle_s)  # the consumer skips the backlog
                except TimeoutError:
                    pass
            self.interruptions += 1
            ms = round(dropped / (self.rate * 2) * 1000 + sink_ms + (self.barge_dropped_ojin_ms - ojin_ms0))
            self.log(
                f"barge_in reason={reason} dropped_audio_ms={ms} dropped_frames={self.barge_dropped_frames - frames0} "
                f"cancel={cancel}"
            )
        finally:
            self._interrupting = False

    def _drain_agent_audio(self) -> int:
        """Drop agent audio waiting for the feeder, held for a not-ready session or half-sent; returns bytes."""
        n = self._held_bytes + len(self._pending) + len(self._audio_buf)
        self._held, self._held_bytes = [], 0
        sentinel = False
        while True:
            try:
                item = self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if item is None:
                sentinel = True
            else:
                n += len(item)
        if sentinel:
            self.queue.put_nowait(None)
        self.barge_dropped_bytes += n
        return n

    def _reset_turn_state(self) -> None:
        self._pending.clear()
        self._audio_buf.clear()
        self._in_turn, self._quiet_samples = False, 0
        self._unanswered_since = None
        self._speaking = False
        played = self._played_ms()
        self._fed_ms = played if played is not None else 0.0  # what is left to render is nothing

    def stop_feeding(self) -> None:
        self.queue.put_nowait(None)

    @property
    def gave_up(self) -> bool:
        """The session failed before it was ever ready and nothing is trying again."""
        return bool(self.error) and not self.ever_ready and self.client is None and self._opening is None

    @property
    def session_open(self) -> bool:
        return self.client is not None

    async def start(self) -> None:
        """Start the workers. Does NOT open the Ojin session; see `request_open`."""
        self._tasks = [asyncio.create_task(self._feeder()), asyncio.create_task(self._supervisor())]

    def request_open(self, reason: str) -> None:
        """Open the Ojin session now unless one is open or opening (call from the loop thread)."""
        if self.client is None and self._opening is None:
            self.log(f"opening ojin session ({reason})")
            self._opening = asyncio.create_task(self._open())

    async def _open(self) -> None:
        from ojin.stv import STVEvent

        self.opens += 1
        self._open_at = self.clock()
        self._unanswered_since = None
        self._dead = ""
        self._fed_ms, self._speaking, self._cut_pts = 0.0, False, None
        self.ready.clear()
        client = self.factory()
        self.client = client

        def on_ready(**_: object) -> None:
            if client is self.client:
                self.ready.set()
                self.ever_ready = True
                self._last_sent = self.clock()

        def on_error(message: str = "", **_: object) -> None:
            if client is self.client:
                self.error = str(message)
                self._dead = f"ojin error: {self.error}"
                self.log(self._dead)

        def on_speaking(started: bool):
            def cb(**_: object) -> None:
                if client is self.client:
                    self._speaking = started

            return cb

        client.add_listener(STVEvent.SESSION_READY, on_ready)
        client.add_listener(STVEvent.BOT_STARTED_SPEAKING, on_speaking(True))
        client.add_listener(STVEvent.BOT_STOPPED_SPEAKING, on_speaking(False))
        client.add_listener(STVEvent.ERROR, on_error)
        try:
            await client.start()
            if client is self.client:
                self._consumer = asyncio.create_task(self._consume(client))
        except Exception as e:  # noqa: BLE001
            self.error = f"ojin session start failed: {type(e).__name__}"
            self._dead = self.error
            self.log(self.error)
        finally:
            self._opening = None

    async def _drop(self, why: str) -> None:
        """Close the current session; the next turn reopens one."""
        self.log(f"closing ojin session: {why}")
        client, self.client = self.client, None
        self.ready.clear()
        self._dead = ""
        self._in_turn, self._quiet_samples = False, 0
        self._pending.clear()
        self._audio_buf.clear()
        self._unanswered_since = None
        self._speaking, self._fed_ms, self._cut_pts = False, 0.0, None
        if self._consumer is not None:
            self._consumer.cancel()
            self._consumer = None
        if client is not None:
            try:
                await client.close()
            except Exception as e:  # noqa: BLE001
                self.log(f"ojin close problem: {type(e).__name__}")

    async def close(self) -> None:
        for t in [*self._tasks, self._opening, self._consumer, self._interrupt_task]:
            if t is not None:
                t.cancel()
        if self.client is not None:
            await self.client.close()

    async def _supervisor(self) -> None:
        while True:
            await asyncio.sleep(self.tick_s)
            if self.client is None or self._opening is not None:
                continue
            now = self.clock()
            self._check_barge(now)  # the agent can go quiet while no user frame arrives
            if self._dead:
                await self._drop(self._dead)
            elif not self.ready.is_set():
                if now - self._open_at > self.ready_timeout_s:
                    self.error = f"ojin session not ready after {self.ready_timeout_s:.0f} s"
                    self.log(self.error)
                    await self._drop("not ready")
            elif self._unanswered_since is not None and now - self._unanswered_since > self.stale_s:
                self.stale_count += 1
                self.error = f"ojin session stale: no video {self.stale_s:.0f} s after audio was sent"
                self.log(self.error)
                await self._drop("stale")
            elif self.idle_recycle_s and not self._in_turn and now - self._last_sent > self.idle_recycle_s:
                await self._drop(f"idle {self.idle_recycle_s:.0f} s (would go stale)")

    async def _send(self, pcm: bytes) -> None:
        self._last_sent = self.clock()
        if self._unanswered_since is None:
            self._unanswered_since = self._last_sent
        self._fed_ms += len(pcm) / (self.rate * 2) * 1000
        await self.client.send_tts_audio(pcm, self.rate, 1)

    def _hold(self, pcm: bytes) -> None:
        self._held.append(pcm)
        self._held_bytes += len(pcm)
        while self._held_bytes > self.hold_max_bytes and self._held:
            old = self._held.pop(0)
            self._held_bytes -= len(old)
            self.held_dropped_bytes += len(old)

    async def _flush_quiet(self) -> None:
        if not self._in_turn:
            self._pending.clear()  # a sound shorter than one feed chunk that never became a turn
        if self._in_turn:
            self._in_turn, self._quiet_samples = False, 0
            if self._pending and self.client is not None:
                await self._send(bytes(self._pending))
            self._pending.clear()

    async def _handle(self, pcm: bytes) -> None:
        epoch = self._epoch
        loud = rms_s16(pcm) >= self.loud_rms
        if self.client is None or not self.ready.is_set():
            if loud:
                self.request_open("agent audio")
            if loud or self._held:
                self._hold(pcm)  # keep trailing quiet frames of the held speech too
            return
        if not self._in_turn:
            if not loud and not self._pending:
                return
            # Collect the first feed chunk BEFORE opening the turn, then open it and send at once. An open turn whose
            # buffer is still empty at the SDK's next 40 ms tick is discarded by it on an idle session ("TTS audio
            # with no target buffer": the whole reply is lost), and live agent audio arrives in 10 ms frames.
            self._pending += pcm
            if len(self._pending) < self.feed_bytes:
                return
            await self.client.start_turn()
            if epoch != self._epoch:
                return  # interrupted while the turn was opening
            self.turns += 1
            self._in_turn, self._quiet_samples = True, 0
        else:
            self._quiet_samples = 0 if loud else self._quiet_samples + len(pcm) // 2
            self._pending += pcm
        while len(self._pending) >= self.feed_bytes:
            chunk = bytes(self._pending[: self.feed_bytes])
            del self._pending[: self.feed_bytes]
            await self._send(chunk)
            if epoch != self._epoch:
                return  # interrupted: the rest of this utterance is dropped
        if self._quiet_samples >= int(self.silence_end_s * self.rate):
            await self._flush_quiet()

    async def _feeder(self) -> None:
        while True:
            if self._held and self.client is not None and self.ready.is_set():
                held, self._held, self._held_bytes = self._held, [], 0
                self.log(f"feeding {sum(map(len, held)) / (self.rate * 2):.1f} s of held agent audio")
                epoch = self._epoch
                for i, frame in enumerate(held):
                    if epoch != self._epoch:
                        self.barge_dropped_bytes += sum(map(len, held[i:]))
                        break  # interrupted: the rest of the held audio is dropped
                    if self.client is None or not self.ready.is_set():
                        self._held = held[i:] + self._held  # session died mid-replay
                        self._held_bytes = sum(map(len, self._held))
                        break
                    await self._handle(frame)
            try:
                pcm = await asyncio.wait_for(self.queue.get(), timeout=0.1 if self._held else self.silence_end_s)
            except TimeoutError:
                await self._flush_quiet()  # frames stopped arriving: treat as silence
                continue
            if pcm is None:
                return
            if pcm and self._muted:
                self.barge_dropped_bytes += len(pcm)  # dequeued just before an interruption
            elif pcm:
                await self._handle(pcm)

    def _drop_stale(self, frame: Any) -> None:
        if hasattr(frame, "pcm"):
            if any(frame.pcm):  # idle ticks carry silence; only speech counts as dropped
                self.barge_dropped_ojin_ms += len(frame.pcm) / (frame.sample_rate * frame.num_channels * 2) * 1000
        elif frame.rgb is not None:
            self.barge_dropped_frames += 1

    async def _consume(self, client: Any) -> None:
        from ojin.stv import STVAudioFrame, STVVideoFrame

        async for frame in client.output_stream():
            if self._cut_pts is not None:
                if frame.pts <= self._cut_pts:
                    self._drop_stale(frame)  # rendered before the cancel, still queued: never publish it
                    continue
                self._cut_seen.set()
            if isinstance(frame, STVVideoFrame) and frame.rgb is not None:
                self._unanswered_since = None
                await self.pacer.wait()
                if self._cut_pts is not None and frame.pts <= self._cut_pts:
                    self._drop_stale(frame)  # the cancel happened while this frame waited for the pacer
                    continue
                self.sink.video(frame.rgb, frame.width, frame.height)
                self.video_frames += 1
            elif isinstance(frame, STVAudioFrame):
                self._audio_buf += frame.pcm
                for piece in chunk_for_sdk(self._audio_buf, frame.sample_rate):
                    self.sink.audio(piece, frame.sample_rate)
                    self.audio_chunks += 1
        if client is self.client:
            self._dead = "ojin output stream ended"
            self.error = self._dead
