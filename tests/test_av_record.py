import json
import shutil
import wave
from types import SimpleNamespace

import numpy as np
import pytest

from ojin_agora_gateway.av_record import (
    AvRecorder,
    audio_envelope,
    build_audio_timeline,
    estimate_av_offset,
    pack_i420,
)

RATE = 16000


def pcm(n, amp=0):
    return np.full(n, amp, dtype=np.int16).tobytes()


def frame(w=16, h=8, y=90, stride=0):
    s = stride or w
    yb = bytes([y] * (s * h))
    ub = bytes([128] * ((s // 2) * (h // 2)))
    return SimpleNamespace(
        width=w, height=h, y_stride=s, u_stride=s // 2, v_stride=s // 2, y_buffer=yb, u_buffer=ub, v_buffer=ub
    )


def test_pack_i420_strips_stride():
    packed, luma = pack_i420(frame(16, 8, stride=24))
    assert len(packed) == 16 * 8 * 3 // 2 and luma.shape == (1, 2)


def test_timeline_inserts_silence_and_trims_before_origin():
    one = pcm(RATE // 10, 1000)  # 100 ms chunk
    chunks = [(0.10, one), (0.60, one)]  # second chunk ends 500 ms after the first: 400 ms gap
    out, sil = build_audio_timeline(chunks, 0.0, RATE)
    assert len(out) // 2 == RATE * 6 // 10 and sil == pytest.approx(0.4)
    out, _ = build_audio_timeline([(0.05, one)], 0.0, RATE)  # starts 50 ms before the origin
    assert len(out) // 2 == RATE // 20


def test_offset_estimate_finds_video_lag():
    fps, n = 25, 250
    rng = np.random.default_rng(0)
    env = np.convolve(rng.random(n) * (rng.random(n) > 0.6), np.ones(5), "same") + 0.0
    lag = 5  # video 200 ms late
    motion = np.concatenate([np.zeros(lag), env[:-lag]])
    res = estimate_av_offset(env, motion, fps)
    assert res["offset_ms"] == 200.0 and res["correlation"] > 0.9
    assert estimate_av_offset(np.zeros(n), motion, fps)["offset_ms"] is None


def test_audio_envelope_bins():
    a = pcm(RATE // 25, 0) + pcm(RATE // 25, 1000)
    env = audio_envelope(a, RATE, 25, 3)
    assert env[0] == 0 and env[1] == 1000 and env[2] == 0


class FakeProc:
    def __init__(self):
        self.written = bytearray()
        self.stdin = SimpleNamespace(write=self.written.extend, close=lambda: None)

    def wait(self, timeout=None):
        return 0


def test_recorder_grid_fills_gaps_drops_bursts_and_writes_timestamps(tmp_path):
    t = [100.0]
    procs, runs = [], []

    def popen(args, **kw):
        procs.append((args, FakeProc()))
        return procs[-1][1]

    rec = AvRecorder(
        tmp_path, clock=lambda: t[0], popen=popen, run=lambda a, **kw: runs.append(a) or SimpleNamespace(returncode=0)
    )
    f = frame()
    size = 16 * 8 * 3 // 2
    rec.on_video("1", f)  # other uid ignored
    assert not procs
    for dt in (0.0, 0.04, 0.041, 0.2):  # third arrives early (dropped); last leaves a gap of 3 held frames
        t[0] = 100.0 + dt
        rec.on_video("2", f)
        if dt == 0.0:
            rec.on_audio("2", pcm(RATE // 5, 2000))
    t[0] = 100.3
    rec.on_audio("2", pcm(RATE // 5, 2000))
    info = rec.close()
    assert "-s" in procs[0][0] and "16x8" in procs[0][0]
    assert len(procs[0][1].written) == size * 6  # idx 0,1 then held 2,3,4 then 5
    assert info["frames"] == 3 and info["dropped"] == 1 and info["mp4"] == str(tmp_path / "viewer_uid2.mp4")
    assert runs and runs[0][0] == "ffmpeg"
    ts = json.loads((tmp_path / "viewer_av_timestamps.json").read_text())
    assert [x["grid_idx"] for x in ts["video_frames"]] == [0, 1, 5]
    with wave.open(str(tmp_path / "viewer_av_audio_uid2.wav")) as w:
        assert w.getframerate() == RATE and w.getnframes() > 0


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_recorder_writes_real_mp4(tmp_path):
    t = [0.0]
    rec = AvRecorder(tmp_path, clock=lambda: t[0])
    for i in range(30):
        t[0] = i * 0.04
        rec.on_video("2", frame(32, 16, y=60 + i * 5))
        rec.on_audio("2", pcm(RATE * 4 // 100, 3000))
    info = rec.close()
    assert info["mp4"] and (tmp_path / "viewer_uid2.mp4").stat().st_size > 0
