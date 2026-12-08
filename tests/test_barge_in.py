"""Barge-in: detector logic and the pump's cancel/drop/reset behaviour, with fakes (no Agora, no Ojin)."""

import asyncio
import struct

import pytest
from ojin.stv import STVAudioFrame, STVEvent, STVVideoFrame
from test_bridge import FakeConn, RecSink, SlowClient, fake_base

from ojin_agora_gateway.barge_in import BargeInConfig, BargeInDetector, UserVad
from ojin_agora_gateway.bridge import BridgePump
from ojin_agora_gateway.bridge_worker import AgoraSink
from ojin_agora_gateway.worker import WorkerConfig


def pcm(value: int, n: int = 160) -> bytes:
    return struct.pack(f"<{n}h", *([value] * n))


LOUD, QUIET, NOISE = 3000, 0, 300  # NOISE is below vad_on_rms (500)


# --- detector ----------------------------------------------------------------------------------------------------


def test_vad_debounce_hysteresis_and_hangover():
    vad = UserVad(BargeInConfig())
    for i in range(30):  # 300 ms of voice: not yet sustained (350 ms)
        vad.frame(1000, 10, i * 0.01)
    assert not vad.sustained
    for i in range(10):  # the hysteresis band (250..500) keeps the run going and counts as voice
        vad.frame(400, 10, 0.3 + i * 0.01)
    assert vad.sustained
    vad.frame(100, 10, 0.5)  # a short gap (< hang 200 ms) does not end the run
    assert vad.sustained
    for _ in range(20):
        vad.frame(100, 10, 0.6)
    assert not vad.sustained and vad.voiced_ms == 0  # gap >= hang resets
    for _ in range(100):  # quiet-band noise never starts a run
        vad.frame(400, 10, 1.0)
    assert vad.voiced_ms == 0


def test_detector_rules():
    d = BargeInDetector(BargeInConfig())
    d.agent_loud(0.0)
    for i in range(40):
        d.user_frame(2000, 10, 0.3 + i * 0.01)
    assert d.check(0.7, busy=False, outstanding_ms=0) is None  # avatar idle: nothing to cut
    d.agent_loud(0.65)
    assert d.check(0.7, busy=True, outstanding_ms=0) is None  # agent still talking: Agora did not interrupt it
    assert d.check(0.9, busy=True, outstanding_ms=0) == "user_voice+agent_stop"
    d.reset()
    assert d.check(0.9, busy=True, outstanding_ms=5000) is None  # reset: old voice no longer counts
    d.user_frame(2000, 10, 1.0)  # a brief sound (not sustained)
    assert d.check(1.1, busy=True, outstanding_ms=500) is None  # little owed: natural end
    assert d.check(1.1, busy=True, outstanding_ms=3000) == "agent_stop"
    assert d.check(3.0, busy=True, outstanding_ms=3000) is None  # the sound was too long ago
    f = BargeInDetector(BargeInConfig(force_ms=500))
    f.agent_loud(0.0)
    for i in range(50):
        f.user_frame(2000, 10, i * 0.01)
    f.agent_loud(0.45)  # the agent is still talking
    assert f.check(0.5, busy=True, outstanding_ms=0) == "user_voice"  # opt-in: cut even if the agent still talks


def test_config_env_defaults_and_flag():
    env = {"AGORA_APP_ID": "a", "AGORA_TOKEN": "t", "AGORA_CHANNEL": "c", "AGORA_UID": "2"}
    c = WorkerConfig.from_env(env)
    assert c.barge_in and c.barge_min_user_ms == 350 and c.barge_vad_on_rms == 500 and c.barge_force_ms == 0
    off = WorkerConfig.from_env({**env, "WORKER_BARGE_IN": "0", "WORKER_BARGE_MIN_USER_MS": "600"})
    assert not off.barge_in and off.barge_min_user_ms == 600
    assert BargeInConfig.from_worker(off).min_user_ms == 600


def test_sink_clear_drops_delayed_audio():
    conn = FakeConn()
    env = {"AGORA_APP_ID": "a", "AGORA_TOKEN": "t", "AGORA_CHANNEL": "c", "AGORA_UID": "2"}
    cfg = WorkerConfig.from_env({**env, "WORKER_AUDIO_DELAY_MS": "200"})
    sink = AgoraSink(conn, fake_base(), cfg, log=lambda *_: None, clock=lambda: 0.0)
    sink.audio(bytes(3200), 16000)  # 100 ms
    sink.audio(bytes(3200), 16000)
    assert sink.clear() == 200 and conn.calls == []
    sink.flush(everything=True)
    assert conn.calls == []  # nothing left to publish


# --- pump ----------------------------------------------------------------------------------------------------------


class BClient:
    """Fake Ojin client with interrupt(). Frames in `q` carry the pts the test gives them."""

    def __init__(self, interrupt_error: Exception | None = None):
        self.listeners, self.calls, self.q = {}, [], asyncio.Queue()
        self.closed, self.interrupts, self.interrupt_error = False, 0, interrupt_error
        self.played_audio_ms = 0.0
        self.post_cut_pts = 1000

    def add_listener(self, ev, cb):
        self.listeners[ev] = cb

    async def start(self):
        self.listeners[STVEvent.SESSION_READY]()

    async def start_turn(self):
        self.calls.append("turn")

    async def send_tts_audio(self, data, rate, ch):
        self.calls.append(("audio", len(data)))

    async def interrupt(self):
        self.interrupts += 1
        if self.interrupt_error:
            raise self.interrupt_error
        await self.q.put(video(self.post_cut_pts, frame_type=0))  # idle face after the cancel
        return True

    async def output_stream(self):
        while True:
            f = await self.q.get()
            if f is None:
                return
            yield f

    async def close(self):
        self.closed = True
        await self.q.put(None)


def video(pts, frame_type=1):
    return STVVideoFrame(rgb=bytes(2 * 2 * 3), source_bytes=b"", width=2, height=2, frame_type=frame_type, pts=pts)


def speech_audio(pts, ms=100):
    return STVAudioFrame(pcm=pcm(2000, 16 * ms), sample_rate=16000, num_channels=1, pts=pts)


class GatePacer:
    """Blocks the consumer on its first video frame until released (so stale frames stay queued)."""

    def __init__(self):
        self.ev = asyncio.Event()

    async def wait(self):
        await self.ev.wait()


class Rig:
    def __init__(self, factory=None, **kw):
        self.t = [0.0]
        self.logs: list[str] = []
        self.clients: list[BClient] = []
        self.sink = RecSink()
        self.sink.cleared = 0
        self.sink.clear = lambda: 0
        cfg = BargeInConfig()
        from ojin_agora_gateway.bridge import Pacer

        kw = {"silence_end_s": 30, "pacer": Pacer(10000), "tick_s": 0.01, "idle_recycle_s": 0, "settle_s": 0.3} | kw
        self.pump = BridgePump(
            factory or self._make, self.sink, log=self.logs.append, clock=lambda: self.t[0],
            barge_in=BargeInDetector(cfg), pts_clock=lambda: 500, **kw,
        )  # fmt: skip

    def _make(self):
        self.clients.append(BClient())
        return self.clients[-1]

    @property
    def client(self) -> BClient:
        return self.clients[-1]

    async def start_speaking(self, frames=20):
        await self.pump.start()
        for _ in range(frames):
            self.pump.feed(pcm(LOUD))
        await asyncio.wait_for(self.pump.ready.wait(), 1)
        await asyncio.sleep(0.25)  # the feeder replays held audio on its next 0.1 s wake-up
        assert self.client.calls[0] == "turn"

    def user(self, level, frames):
        for _ in range(frames):
            self.pump.feed_user(pcm(level))

    async def settle(self):
        if self.pump._interrupt_task is not None:
            await asyncio.wait_for(self.pump._interrupt_task, 2)

    def barge_lines(self):
        return [x for x in self.logs if x.startswith("barge_in ")]


async def test_interrupt_mid_utterance_drops_everything_and_next_turn_works():
    rig = Rig(pacer=GatePacer())
    await rig.start_speaking()
    c, pump = rig.client, rig.pump
    for i in range(3):  # stale speech already rendered by Ojin and queued behind the pacer
        await c.q.put(video(100 + i))
    await c.q.put(speech_audio(103))
    c.played_audio_ms = 100
    pump.sink.clear = lambda: 80  # the sink still held 80 ms of delayed audio
    await asyncio.sleep(0.02)
    rig.t[0] = 0.5  # the agent stopped speaking 0.5 s ago ...
    rig.user(LOUD, 40)  # ... and the user talks for 400 ms
    await asyncio.sleep(0.02)
    pump.pacer.ev.set()
    await rig.settle()
    assert c.interrupts == 1 and pump.interruptions == 1 and not c.closed
    assert len(rig.barge_lines()) == 1
    line = rig.barge_lines()[0]
    assert "reason=user_voice+agent_stop" in line and "dropped_frames=3" in line and "cancel=sent" in line
    assert "dropped_audio_ms=" in line and "transcript" not in line
    ms = int(line.split("dropped_audio_ms=")[1].split()[0])
    assert ms >= 80 + 100  # sink 80 + the stale Ojin audio 100 (+ any agent audio not yet sent)
    assert [v[1:] for v in rig.sink.v] == [(2, 2)] and len(rig.sink.v) == 1  # only the idle face, no stale speech
    assert pump.queue.empty() and not pump._pending and not pump._in_turn
    # the rest of the interrupted utterance (agent frames in flight) is dropped, no new turn
    rig.t[0] = 0.55
    for _ in range(10):
        pump.feed(pcm(LOUD))
    await asyncio.sleep(0.05)
    assert c.calls.count("turn") == 1 and pump.barge_dropped_bytes > 0
    # a new utterance after a quiet gap is a normal turn
    rig.t[0] = 2.0
    for _ in range(10):
        pump.feed(pcm(LOUD))
    await asyncio.sleep(0.05)
    assert c.calls.count("turn") == 2 and pump.turns == 2
    # second interruption works the same way
    rig.t[0] = 3.0
    rig.user(LOUD, 40)
    await asyncio.sleep(0.02)
    await rig.settle()
    assert c.interrupts == 2 and pump.interruptions == 2 and len(rig.barge_lines()) == 2
    await pump.close()


async def test_interrupt_before_first_frame_and_while_audio_is_held():
    rig = Rig()
    await rig.start_speaking()  # turn open, audio sent, Ojin has produced no frame yet
    rig.t[0] = 0.5
    rig.user(LOUD, 40)
    await rig.settle()
    assert rig.client.interrupts == 1 and rig.sink.v == [(12, 2, 2)]  # just the idle face
    await rig.pump.close()
    # session not ready: audio is held; a manual interrupt (e.g. an Agora event) drops it
    f = []
    rig2 = Rig(factory=lambda: f.append(SlowClient()) or f[-1])
    await rig2.pump.start()
    for _ in range(10):
        rig2.pump.feed(pcm(LOUD))
    await asyncio.sleep(0.05)
    assert rig2.pump._held
    await rig2.pump.interrupt("agora_event")
    line = rig2.barge_lines()[0]
    assert not rig2.pump._held and "reason=agora_event" in line and "cancel=none" in line
    f[0].release()
    await asyncio.sleep(0.2)
    assert f[0].calls == []  # nothing of the interrupted utterance is ever sent
    await rig2.pump.close()


async def test_interrupt_right_at_the_end_while_avatar_still_renders_tail():
    rig = Rig()
    await rig.start_speaking()
    pump, c = rig.pump, rig.client
    pump._in_turn = False  # the agent finished: turn closed, but Ojin is still rendering the tail
    c.played_audio_ms = 1e6  # nothing owed yet; the avatar is idle until Ojin reports speech
    rig.t[0] = 0.3
    rig.user(LOUD, 40)
    await asyncio.sleep(0.02)
    assert c.interrupts == 0  # Ojin has not said it is speaking and nothing is owed: idle, nothing to cut
    c.listeners[STVEvent.BOT_STARTED_SPEAKING]()
    rig.user(LOUD, 40)
    await rig.settle()
    assert c.interrupts == 1
    c.listeners[STVEvent.BOT_STOPPED_SPEAKING]()
    await pump.close()


async def test_noise_cough_and_loud_agent_do_not_interrupt():
    rig = Rig()
    await rig.start_speaking()
    c = rig.client
    rig.t[0] = 0.5  # agent quiet
    rig.user(NOISE, 300)  # 3 s of noise below the VAD threshold
    rig.user(LOUD, 20)  # a 200 ms cough
    rig.user(QUIET, 30)
    rig.user(LOUD, 20)  # another one
    await asyncio.sleep(0.05)
    assert c.interrupts == 0 and rig.pump.interruptions == 0
    rig.t[0] = 5.0
    for _ in range(5):
        rig.pump.feed(pcm(LOUD))  # the agent is still talking: Agora did not accept the interruption
    rig.user(LOUD, 80)
    await asyncio.sleep(0.05)
    assert c.interrupts == 0 and rig.barge_lines() == []
    await rig.pump.close()


async def test_user_speaks_while_avatar_idle_needs_no_interrupt():
    rig = Rig()
    await rig.pump.start()
    rig.pump.request_open("test")
    await asyncio.wait_for(rig.pump.ready.wait(), 1)
    rig.t[0] = 10.0
    rig.user(LOUD, 100)
    await asyncio.sleep(0.05)
    assert rig.client.interrupts == 0 and rig.pump.interruptions == 0 and rig.barge_lines() == []
    await rig.pump.close()


async def test_agent_stops_with_much_owed_and_a_recent_user_sound_interrupts():
    rig = Rig()
    await rig.pump.start()
    for _ in range(300):  # 3 s of agent speech fed, Ojin has played none of it yet
        rig.pump.feed(pcm(LOUD))
    await asyncio.wait_for(rig.pump.ready.wait(), 1)
    await asyncio.sleep(0.2)
    pump, c = rig.pump, rig.client
    assert pump.outstanding_ms() >= 2000
    rig.t[0] = 0.5
    await asyncio.sleep(0.1)
    assert c.interrupts == 0  # agent quiet, much owed, but no user sound: could be a natural end
    rig.user(LOUD, 10)  # a short sound, below the debounce
    await asyncio.sleep(0.05)
    await rig.settle()
    assert c.interrupts == 1 and "reason=agent_stop" in rig.barge_lines()[0]
    await pump.close()


async def test_cancel_error_closes_session_and_next_turn_reopens():
    rig = Rig()
    made = rig.clients

    def factory():
        made.append(BClient(interrupt_error=RuntimeError("ws closed") if not made else None))
        return made[-1]

    rig.pump.factory = factory
    await rig.start_speaking()
    rig.t[0] = 0.5
    rig.user(LOUD, 40)
    await rig.settle()
    pump = rig.pump
    assert made[0].interrupts == 1 and made[0].closed and pump.cancel_errors == 1 and pump.interruptions == 1
    assert "cancel=error" in rig.barge_lines()[0] and pump.error == "ojin cancel failed: RuntimeError"
    assert not pump.session_open
    rig.t[0] = 3.0  # fresh utterance: a new session is opened and renders it
    for _ in range(10):
        pump.feed(pcm(LOUD))
    await asyncio.sleep(0.3)
    assert len(made) == 2 and made[1].calls[0] == "turn" and pump.opens == 2
    await pump.close()


async def test_barge_in_off_never_interrupts():
    pump = BridgePump(lambda: BClient(), RecSink(), log=lambda *_: None, barge_in=None)
    pump.feed_user(pcm(LOUD))  # ignored, no error
    pump.feed(pcm(LOUD))
    assert pump.queue.qsize() == 1


@pytest.mark.parametrize("n", [1, 2])
async def test_interrupt_is_not_reentrant(n):
    rig = Rig()
    await rig.start_speaking()
    rig.t[0] = 0.5
    rig.user(LOUD, 40 * n + 40)  # user keeps talking through the whole interruption
    await rig.settle()
    await asyncio.sleep(0.05)
    assert rig.client.interrupts == 1 and len(rig.barge_lines()) == 1
    await rig.pump.close()
