import asyncio
import struct
from types import SimpleNamespace

import numpy as np
import pytest
from ojin.stv import STVAudioFrame, STVEvent, STVVideoFrame

from ojin_agora_gateway.bridge import BridgePump, Pacer, chunk_for_sdk
from ojin_agora_gateway.bridge_worker import AgoraSink
from ojin_agora_gateway.media import i420_to_rgb, prepare_rgb, rgb_to_i420, write_png
from ojin_agora_gateway.viewer import VideoStats
from ojin_agora_gateway.worker import WorkerConfig


def pcm(value: int, n: int = 160) -> bytes:
    return struct.pack(f"<{n}h", *([value] * n))


# --- media ---------------------------------------------------------------


def test_i420_size_and_roundtrip_colour():
    arr = np.zeros((4, 6, 3), dtype=np.uint8)
    arr[..., 0] = 200  # flat red-ish colour survives chroma subsampling
    arr[..., 1], arr[..., 2] = 60, 30
    buf = rgb_to_i420(arr)
    assert len(buf) == 6 * 4 * 3 // 2
    y, u, v = bytes(buf[:24]), bytes(buf[24:30]), bytes(buf[30:])
    back = i420_to_rgb(y, u, v, 6, 4)
    assert np.abs(back.astype(int) - arr.astype(int)).max() <= 3


def test_i420_rejects_odd_and_prepare_crops_and_downscales():
    with pytest.raises(ValueError):
        rgb_to_i420(np.zeros((3, 4, 3), dtype=np.uint8))
    arr, w, h = prepare_rgb(bytes(9 * 9 * 3), 9, 9, 1)
    assert (w, h) == (8, 8)
    arr, w, h = prepare_rgb(bytes(800 * 1440 * 3), 800, 1440, 2)
    assert (w, h) == (400, 720)


def test_i420_to_rgb_honours_strides():
    w, h, stride = 4, 2, 8
    y = bytes([100] * stride * h)
    u = bytes([128] * (stride // 2) * (h // 2))
    out = i420_to_rgb(y, u, u, w, h, stride, stride // 2, stride // 2)
    assert out.shape == (2, 4, 3) and abs(int(out[0, 0, 0]) - 98) <= 2


def test_write_png(tmp_path):
    p = tmp_path / "a.png"
    write_png(p, np.zeros((2, 3, 3), dtype=np.uint8))
    assert p.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


# --- chunking and pacing -------------------------------------------------


def test_chunk_for_sdk_whole_10ms_and_carry():
    buf = bytearray(bytes(320 + 100))  # 10 ms at 16k = 320 bytes
    assert [len(c) for c in chunk_for_sdk(buf, 16000)] == [320]
    assert len(buf) == 100
    assert [len(c) for c in chunk_for_sdk(buf, 16000, final=True)] == [320] and not buf
    assert len(chunk_for_sdk(bytearray(480), 24000)[0]) == 480


async def test_pacer_holds_to_fps_and_resets_when_late():
    now = [0.0]
    slept: list[float] = []

    async def sleep(s):
        slept.append(round(s, 3))
        now[0] += s

    p = Pacer(25, clock=lambda: now[0], sleep=sleep)
    for _ in range(3):  # burst of three frames at the same instant
        await p.wait()
    assert slept == [0.04, 0.04]
    now[0] += 5  # long stall: no catch-up burst
    slept.clear()
    await p.wait()
    await p.wait()
    assert slept == [0.04]


# --- pump with a fake Ojin client ----------------------------------------


class FakeClient:
    def __init__(self):
        self.listeners, self.calls = {}, []
        self.q: asyncio.Queue = asyncio.Queue()
        self.closed = False

    def add_listener(self, ev, cb):
        self.listeners[ev] = cb

    async def start(self):
        self.listeners[STVEvent.SESSION_READY]()

    async def start_turn(self):
        self.calls.append(("turn",))
        for i in range(2):
            await self.q.put(
                STVVideoFrame(rgb=bytes(2 * 2 * 3), source_bytes=b"", width=2, height=2, frame_type=1, pts=i)
            )
        await self.q.put(STVAudioFrame(pcm=bytes(700), sample_rate=16000, num_channels=1, pts=0))
        await self.q.put(STVVideoFrame(rgb=None, source_bytes=b"", width=2, height=2, frame_type=0, pts=3))

    async def send_tts_audio(self, data, rate, ch):
        self.calls.append(("audio", len(data), rate, ch))

    async def output_stream(self):
        while True:
            f = await self.q.get()
            if f is None:
                return
            yield f

    async def close(self):
        self.closed = True
        await self.q.put(None)


class RecSink:
    def __init__(self):
        self.v, self.a = [], []

    def video(self, rgb, w, h):
        self.v.append((len(rgb), w, h))

    def audio(self, pcm_, rate):
        self.a.append((len(pcm_), rate))


async def test_pump_turns_feed_and_publish():
    client, sink = FakeClient(), RecSink()
    pump = BridgePump(lambda: client, sink, silence_end_s=0.1, pacer=Pacer(1000), log=lambda *_: None)
    await pump.start()
    pump.feed(pcm(0))  # silence before speech opens no turn and no session
    await asyncio.sleep(0.02)
    assert client.calls == [] and not pump.session_open
    for _ in range(10):  # 100 ms of speech: opens the session lazily, audio is held then fed
        pump.feed(pcm(3000))
    await asyncio.wait_for(pump.ready.wait(), 1)
    await asyncio.sleep(0.25)
    assert client.calls[0] == ("turn",)
    assert sum(c[1] for c in client.calls if c[0] == "audio") >= 1280 - 1280 % 1  # fed in 40 ms (1280 byte) chunks
    assert all(c[2:] == (16000, 1) for c in client.calls if c[0] == "audio")
    await asyncio.sleep(0.3)  # frames stop: the turn closes by wall clock, tail flushed
    for _ in range(4):  # a new utterance (one feed chunk) opens a second turn
        pump.feed(pcm(3000))
    await asyncio.sleep(0.05)
    assert pump.turns == 2
    assert sink.v[:2] == [(12, 2, 2), (12, 2, 2)] and pump.video_frames >= 2  # rgb=None frames are skipped
    assert sink.a and all(n % 320 == 0 and r == 16000 for n, r in sink.a)
    await pump.close()
    assert client.closed


async def test_pump_records_ojin_error():
    class Bad(FakeClient):
        async def start(self):
            self.listeners[STVEvent.ERROR](message="boom", fatal=True)

    c = Bad()
    pump = BridgePump(lambda: c, RecSink(), log=lambda *_: None)
    await pump.start()
    pump.request_open("test")
    await asyncio.sleep(0.05)
    assert pump.error == "boom"
    await pump.close()


# --- lazy session, buffering, stale, reopen ------------------------------------


class SlowClient(FakeClient):
    """SESSION_READY only when `release()` is called."""

    def __init__(self):
        super().__init__()
        self.started = False

    async def start(self):
        self.started = True

    def release(self):
        self.listeners[STVEvent.SESSION_READY]()


class Factory:
    def __init__(self, cls=FakeClient):
        self.cls, self.made = cls, []

    def __call__(self):
        self.made.append(self.cls())
        return self.made[-1]


def mkpump(factory, sink=None, **kw):
    kw = {"silence_end_s": 0.1, "pacer": Pacer(1000), "log": lambda *_: None, "tick_s": 0.01} | kw
    return BridgePump(factory, sink or RecSink(), **kw)


async def test_session_not_opened_until_trigger_then_user_join_opens():
    f = Factory()
    pump = mkpump(f)
    await pump.start()
    await asyncio.sleep(0.05)
    assert f.made == []  # nothing at worker start
    pump.request_open("client joined")
    pump.request_open("again")  # idempotent
    await asyncio.wait_for(pump.ready.wait(), 1)
    assert len(f.made) == 1 and pump.opens == 1
    await pump.close()


async def test_audio_is_buffered_until_ready_then_fed_in_order_and_bounded():
    f = Factory(SlowClient)
    pump = mkpump(f, hold_max_s=0.1)  # 3200 bytes
    await pump.start()
    for _ in range(5):  # 5 x 320 bytes of loud audio, plus a marker of a different level
        pump.feed(pcm(3000))
    pump.feed(pcm(4000))
    await asyncio.sleep(0.05)
    c = f.made[0]
    assert c.started and c.calls == [] and pump.held_dropped_bytes == 0
    for _ in range(20):
        pump.feed(pcm(3000))
    await asyncio.sleep(0.05)
    assert pump.held_dropped_bytes > 0 and c.calls == []  # bounded, oldest dropped
    c.release()
    await asyncio.sleep(0.3)
    assert c.calls[0] == ("turn",)
    assert sum(x[1] for x in c.calls if x[0] == "audio") == 3200  # exactly the retained 0.1 s
    await pump.close()


async def test_never_ready_logs_and_reports_error():
    logs: list[str] = []
    f = Factory(SlowClient)
    pump = mkpump(f, ready_timeout_s=0.05, log=logs.append)
    await pump.start()
    pump.request_open("test")
    await asyncio.sleep(0.2)
    assert "not ready" in pump.error
    assert any("not ready" in x for x in logs) and f.made[0].closed
    assert pump.gave_up
    await pump.close()


async def test_stale_session_detected_when_no_video_follows_audio():
    class Mute(FakeClient):
        async def start_turn(self):
            self.calls.append(("turn",))  # sends nothing back

    f = Factory(Mute)
    pump = mkpump(f, stale_s=0.1, idle_recycle_s=0)
    await pump.start()
    for _ in range(10):
        pump.feed(pcm(3000))
    await asyncio.sleep(0.5)
    assert "stale" in pump.error and pump.stale_count == 1 and f.made[0].closed
    assert not pump.session_open
    await pump.close()


async def test_reopens_on_next_turn_after_stream_ends_and_after_idle_recycle():
    f = Factory()
    sink = RecSink()
    pump = mkpump(f, sink, idle_recycle_s=0.15)
    await pump.start()
    for _ in range(4):
        pump.feed(pcm(3000))
    await asyncio.wait_for(pump.ready.wait(), 1)
    await asyncio.sleep(0.6)  # turn closes, then the idle session is recycled
    assert not pump.session_open and f.made[0].closed
    for _ in range(4):  # next turn opens a fresh session and is rendered
        pump.feed(pcm(3000))
    await asyncio.sleep(0.4)
    assert len(f.made) == 2 and pump.opens == 2 and any(c[0] == "turn" for c in f.made[1].calls)
    await pump.close()


async def test_turn_opens_only_once_a_whole_feed_chunk_is_ready_and_audio_follows_at_once():
    class Probe(FakeClient):
        async def start_turn(self):
            self.ready_at_turn = len(pump._pending)  # what is ready at the moment the turn opens
            await super().start_turn()

    f = Factory(Probe)
    pump = mkpump(f)
    await pump.start()
    pump.request_open("test")
    await asyncio.wait_for(pump.ready.wait(), 1)
    for _ in range(8):  # live agent audio: 10 ms frames, 10 ms apart
        pump.feed(pcm(3000))
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    c = f.made[0]
    assert c.ready_at_turn == 1280  # a whole 40 ms chunk was collected before the turn opened
    assert [x[0] for x in c.calls[:2]] == ["turn", "audio"]  # and the first chunk follows at once
    await pump.close()


async def test_user_speech_reopens_an_idle_recycled_session_before_the_agent_answers():
    f = Factory()
    pump = mkpump(f, idle_recycle_s=0.15)
    await pump.start()
    pump.request_open("test")
    await asyncio.wait_for(pump.ready.wait(), 1)
    await asyncio.sleep(0.5)  # idle: recycled
    assert not pump.session_open and len(f.made) == 1
    for _ in range(10):  # 100 ms of user voice: too short to count
        pump.feed_user(pcm(3000))
    for _ in range(35):  # a real pause (350 ms) resets the run
        pump.feed_user(pcm(0))
    for _ in range(20):
        pump.feed_user(pcm(3000))
    pump.feed_user(pcm(0))  # a dip between words does not
    for _ in range(10):
        pump.feed_user(pcm(3000))
    await asyncio.sleep(0.05)
    assert len(f.made) == 1  # 300 ms of voice so far
    for _ in range(20):  # now 500 ms
        pump.feed_user(pcm(3000))
    await asyncio.wait_for(pump.ready.wait(), 1)
    assert len(f.made) == 2 and pump.opens == 2
    for _ in range(50):  # an open session is not reopened; quiet user audio does nothing
        pump.feed_user(pcm(3000))
    await asyncio.sleep(0.05)
    assert len(f.made) == 2
    await pump.close()


async def test_quiet_user_audio_never_opens_the_session():
    f = Factory()
    pump = mkpump(f)
    await pump.start()
    for _ in range(200):
        pump.feed_user(pcm(50))
    await asyncio.sleep(0.05)
    assert f.made == []
    await pump.close()


async def test_output_stream_ending_mid_call_drops_session_and_next_turn_reopens():
    f = Factory()
    pump = mkpump(f, idle_recycle_s=0)
    await pump.start()
    pump.request_open("test")
    await asyncio.wait_for(pump.ready.wait(), 1)
    await f.made[0].q.put(None)
    await asyncio.sleep(0.1)
    assert "stream ended" in pump.error and not pump.session_open
    for _ in range(4):
        pump.feed(pcm(3000))
    await asyncio.sleep(0.3)
    assert len(f.made) == 2 and f.made[1].calls[0] == ("turn",)
    await pump.close()


def test_sink_audio_delay_holds_audio_until_due():
    t = [0.0]
    conn = FakeConn()
    sink = AgoraSink(conn, fake_base(), cfg(WORKER_AUDIO_DELAY_MS="200"), log=lambda *_: None, clock=lambda: t[0])
    sink.audio(bytes(320), 16000)
    assert conn.calls == []  # delayed
    t[0] = 0.1
    sink.video(bytes(4 * 4 * 3), 4, 4)
    assert ("pcm", 320, 16000, 1) not in conn.calls  # the track is published with the video, the speech is not due
    t[0] = 0.25
    sink.video(bytes(4 * 4 * 3), 4, 4)
    assert conn.calls[-1] == ("pcm", 320, 16000, 1) and conn.calls.count("puba") == 1
    sink.audio(bytes(320), 16000)
    sink.flush(everything=True)
    assert conn.calls.count(("pcm", 320, 16000, 1)) == 2
    assert cfg().audio_delay_ms == 140 and cfg(WORKER_AUDIO_DELAY_MS="150").audio_delay_ms == 150


# --- Agora sink ------------------------------------------------------------


class FakeConn:
    def __init__(self):
        self.calls = []
        self.frames = []

    def set_video_encoder_configuration(self, cfg):
        self.calls.append(("enc", cfg.dimensions.width, cfg.dimensions.height, cfg.frame_rate))
        return 0

    def publish_video(self):
        self.calls.append("pubv")
        return 0

    def publish_audio(self):
        self.calls.append("puba")
        return 0

    def push_video_frame(self, f):
        self.frames.append(f)
        return 0

    def push_audio_pcm_data(self, data, rate, ch):
        self.calls.append(("pcm", len(data), rate, ch))
        return 0


def fake_base():
    ns = SimpleNamespace()
    ns.VideoDimensions = lambda **kw: SimpleNamespace(**kw)
    ns.VideoEncoderConfiguration = lambda **kw: SimpleNamespace(**kw)
    ns.ExternalVideoFrame = lambda **kw: SimpleNamespace(**kw)
    return ns


def cfg(**kw):
    env = {"AGORA_APP_ID": "a", "AGORA_TOKEN": "t", "AGORA_CHANNEL": "c", "AGORA_UID": "2"}
    return WorkerConfig.from_env({**env, **kw})


def test_sink_publishes_i420_after_downscale_once():
    conn = FakeConn()
    sink = AgoraSink(conn, fake_base(), cfg(WORKER_VIDEO_DOWNSCALE="2"), log=lambda *_: None)
    rgb = bytes(8 * 4 * 3)
    sink.video(rgb, 8, 4)
    sink.video(rgb, 8, 4)
    sink.video(bytes(6 * 4 * 3), 6, 4)  # size change is dropped
    assert conn.calls == [("enc", 4, 2, 25), "pubv", "puba"]  # audio is published with the video, before any speech
    f = conn.frames[0]
    assert (f.type, f.format, f.stride, f.height) == (1, 1, 4, 2) and len(f.buffer) == 4 * 2 * 3 // 2
    assert isinstance(f.buffer, bytearray) and len(conn.frames) == 2


def test_sink_audio_publishes_track_once_and_can_be_disabled():
    conn = FakeConn()
    sink = AgoraSink(conn, fake_base(), cfg(WORKER_AUDIO_DELAY_MS="0"), log=lambda *_: None)
    sink.audio(bytes(320), 16000)
    sink.audio(bytes(320), 16000)
    assert conn.calls == ["puba", ("pcm", 320, 16000, 1), ("pcm", 320, 16000, 1)]
    quiet = FakeConn()
    AgoraSink(quiet, fake_base(), cfg(WORKER_PUBLISH_AUDIO="0"), log=lambda *_: None).audio(bytes(320), 16000)
    assert quiet.calls == []


def test_sink_audio_track_is_published_with_the_first_video_frame_not_the_first_speech():
    conn = FakeConn()
    sink = AgoraSink(conn, fake_base(), cfg(WORKER_AUDIO_DELAY_MS="0"), log=lambda *_: None)
    sink.video(bytes(4 * 4 * 3), 4, 4)
    assert "puba" in conn.calls
    sink.audio(bytes(320), 16000)
    assert conn.calls.count("puba") == 1  # not published a second time
    quiet = FakeConn()
    AgoraSink(quiet, fake_base(), cfg(WORKER_PUBLISH_AUDIO="0"), log=lambda *_: None).video(bytes(4 * 4 * 3), 4, 4)
    assert "puba" not in quiet.calls


def test_sink_counts_push_errors():
    conn = FakeConn()
    conn.push_video_frame = lambda f: -3
    sink = AgoraSink(conn, fake_base(), cfg(), log=lambda *_: None)
    sink.video(bytes(4 * 4 * 3), 4, 4)
    assert sink.push_errors == {"video": 1}


def test_worker_config_bridge_fields_and_secret_hidden():
    c = cfg(WORKER_MODE="bridge", OJIN_API_KEY="sekret", OJIN_FACE_CONFIG_ID="f")
    assert c.mode == "bridge" and c.ojin_face_config_id == "f" and "sekret" not in repr(c)
    assert cfg().mode == "capture" and cfg().video_downscale == 2


# --- viewer stats -------------------------------------------------------------


def test_video_stats_snapshots_and_fps(tmp_path):
    t = [0.0]
    vs = VideoStats(tmp_path, snap_every_s=1.0, max_snaps=2, clock=lambda: t[0])
    w, h = 4, 2
    frame = SimpleNamespace(
        width=w, height=h, y_stride=w, u_stride=w // 2, v_stride=w // 2,
        y_buffer=bytes([90] * 8), u_buffer=bytes([128] * 2), v_buffer=bytes([128] * 2),
    )  # fmt: skip
    for i in range(51):  # 50 intervals of 40 ms = 2 s at 25 fps
        t[0] = i * 0.04
        vs.on_frame("2", frame)
    s = vs.summary()["2"]
    assert s["frames"] == 51 and s["fps"] == 25.0 and (s["width"], s["height"]) == (4, 2)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["viewer_video_uid2_01.png", "viewer_video_uid2_02.png"]


async def test_each_user_utterance_is_logged_once_and_short_sounds_are_not():
    logs: list[str] = []
    pump = mkpump(Factory(), log=logs.append)
    await pump.start()
    for _ in range(10):  # 100 ms: a click, not speech
        pump.feed_user(pcm(3000))
    for _ in range(35):
        pump.feed_user(pcm(0))
    for _ in range(90):  # 900 ms of voice, then a pause ends the run
        pump.feed_user(pcm(3000))
    for _ in range(60):
        pump.feed_user(pcm(0))
    assert [x for x in logs if x.startswith("user speech")] == ["user speech 0.9 s"]
    await pump.close()


def test_stamped_log_prefixes_utc_wall_time():
    from ojin_agora_gateway.bridge_worker import stamped

    out: list[str] = []
    stamped(out.append, now=lambda: 1796643905.0423)("hello")
    assert out == ["11:45:05.042 hello"]
