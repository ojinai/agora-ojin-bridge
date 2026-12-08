import struct
import wave
from types import SimpleNamespace

import pytest

from ojin_agora_gateway.spawner import build_env, docker_run
from ojin_agora_gateway.worker import AudioDumpObserver, WavDumper, WorkerConfig, rms_s16


def pcm(value: int, n: int = 160) -> bytes:
    return struct.pack(f"<{n}h", *([value] * n))


def test_config_from_env_requires_all():
    with pytest.raises(ValueError, match="AGORA_TOKEN"):
        WorkerConfig.from_env({"AGORA_APP_ID": "a", "AGORA_CHANNEL": "c", "AGORA_UID": "2"})
    cfg = WorkerConfig.from_env(
        {"AGORA_APP_ID": "a", "AGORA_TOKEN": "sekrettoken", "AGORA_CHANNEL": "c", "AGORA_UID": "2"}
    )
    assert cfg.uid == "2" and "sekrettoken" not in repr(cfg)


def test_rms():
    assert rms_s16(pcm(1000)) == pytest.approx(1000)
    assert rms_s16(b"") == 0.0


def test_dumper_writes_wav_per_uid_and_stats(tmp_path):
    d = WavDumper(tmp_path)
    for _ in range(100):
        d.write("1", pcm(3000))
    d.write("7", pcm(0))
    stats = d.close()
    with wave.open(str(tmp_path / "agent_audio_uid1.wav")) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()) == (1, 2, 16000, 16000)
    assert stats["1"]["duration_s"] == 1.0 and stats["1"]["rms"] == pytest.approx(3000)
    assert stats["7"]["rms"] == 0.0 and d.last_audio_at is not None


def test_observer_dumps_frames(tmp_path):
    d = WavDumper(tmp_path)
    o = AudioDumpObserver(d)
    frame = SimpleNamespace(buffer=bytearray(pcm(500)), samples_per_sec=16000, channels=1, bytes_per_sample=2)
    assert o.on_playback_audio_frame_before_mixing(None, "ch", 1, frame, 0, None) == 1
    assert o.frames_seen == 1 and o.formats == {(16000, 1, 2)}
    assert d.close()["1"]["duration_s"] == 0.01


def test_build_env_rejects_newlines():
    assert build_env({"A": "b"}) == "A=b\n"
    with pytest.raises(ValueError):
        build_env({"A": "b\nC=d"})


def test_docker_run_uses_env_file_not_argv_and_deletes_it():
    seen = {}

    def fake_popen(args, **kw):
        path = args[args.index("--env-file") + 1]
        seen["content"] = open(path).read()
        seen["path"] = path
        seen["argv"] = " ".join(args)
        return SimpleNamespace()

    docker_run({"AGORA_TOKEN": "sekret-value"}, name="w", popen=fake_popen, env_read_wait_s=0)
    assert "sekret-value" in seen["content"] and "sekret-value" not in seen["argv"]
    import os

    assert not os.path.exists(seen["path"])


async def test_docker_session_starter_spawns_and_stops():
    from ojin_agora_gateway.ports import StartContext
    from ojin_agora_gateway.spawner import DockerSessionStarter

    calls = {"popen": [], "run": []}

    def fake_popen(args, **kw):
        calls["popen"].append(args)
        return SimpleNamespace()

    s = DockerSessionStarter(popen=fake_popen, run=lambda a, **kw: calls["run"].append(a), env_read_wait_s=0)
    ctx = StartContext(session_id="s/1", ojin_face_config_id="face", api_key="ojin-secret", app_id="app", token="tok",
                       channel="ch", uid="2", agora_agent_id="ag")  # fmt: skip
    await s.start(ctx)
    assert "ojin-secret" not in " ".join(calls["popen"][0]) and "ojin-agora-worker-s1" in calls["popen"][0]
    await s.stop("s/1")
    assert calls["run"] == [["docker", "rm", "-f", "ojin-agora-worker-s1"]] and not s.procs
