import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ojin_agora_gateway.adapters import AgoraAgentLauncher, DockerWorkerSpawner, RtcTokenMinter, build_no_avatar_agent
from ojin_agora_gateway.manager import SessionConfig, SessionManager
from ojin_agora_gateway.sessions import Busy


class FakeAgent:
    agent_id = "agent-1"

    def __init__(self, fail_stop=False):
        self.said, self.stopped, self.fail_stop = [], 0, fail_stop

    def say(self, text):
        self.said.append(text)

    def stop(self):
        self.stopped += 1
        if self.fail_stop:
            raise RuntimeError("boom")


class FakeLauncher:
    def __init__(self, fail_start=False, fail_stop=False):
        self.fail_start, self.fail_stop, self.started = fail_start, fail_stop, []

    def start(self, cfg, name):
        if self.fail_start:
            raise RuntimeError("agora down")
        self.started.append((cfg, name))
        return FakeAgent(self.fail_stop)


class FakeMinter:
    def mint(self, channel, uid, ttl_s):
        return f"tok-{channel}-{uid}-{ttl_s}"


class FakeSpawner:
    def __init__(self):
        self.spawned, self.stopped = [], []

    def spawn(self, env, name):
        self.spawned.append((env, name))
        return SimpleNamespace(poll=lambda: None)

    def stop(self, name):
        self.stopped.append(name)


def make(**kw):
    sp = FakeSpawner()
    ln = kw.pop("launcher", FakeLauncher())
    return SessionManager(app_id="app", launcher=ln, minter=FakeMinter(), spawner=sp, **kw), sp, ln


def cfg(**kw):
    return SessionConfig(channel="ch", ojin_face_config_id="face", ojin_api_key="sekret", **kw)


def test_create_spawns_worker_with_token_and_starts_agent():
    m, sp, ln = make()
    s = m.create(cfg())
    env, name = sp.spawned[0]
    assert env["AGORA_TOKEN"] == "tok-ch-2-600" and env["AGORA_UID"] == "2" and env["WORKER_MODE"] == "bridge"
    assert env["WORKER_AGENT_UID"] == "1" and env["OJIN_FACE_CONFIG_ID"] == "face" and env["AGORA_APP_ID"] == "app"
    assert ln.started[0][1] == name == s.worker_name and s.worker_alive()
    s.say("hello")
    assert s.agent.said == ["hello"] and "sekret" not in repr(cfg())


def test_stop_tears_down_both_and_frees_the_slot():
    m, sp, _ = make()
    s = m.create(cfg())
    assert m.stop(s.session_id) == [] and s.agent.stopped == 1 and sp.stopped == [s.worker_name]
    assert m.sessions == {} and m.stop(s.session_id) == []
    m.create(cfg())  # slot is free again


def test_stop_attempts_both_when_one_fails():
    m, sp, _ = make(launcher=FakeLauncher(fail_stop=True))
    s = m.create(cfg())
    assert m.stop(s.session_id) == ["agent"] and sp.stopped == [s.worker_name]


def test_agent_start_failure_rolls_back_worker():
    m, sp, _ = make(launcher=FakeLauncher(fail_start=True))
    with pytest.raises(RuntimeError):
        m.create(cfg())
    assert sp.stopped == [sp.spawned[0][1]] and m.sessions == {}


def test_busy_and_uid_rules():
    m, _, _ = make()
    m.create(cfg())
    with pytest.raises(Busy):
        m.create(cfg())
    m2, _, _ = make()
    for bad in (cfg(worker_uid="1"), cfg(remote_uids=("2",))):
        with pytest.raises(ValueError):
            m2.create(bad)


def test_stop_all():
    m, sp, _ = make(max_sessions=2)
    m.create(cfg())
    m.create(cfg())
    m.stop_all()
    assert len(sp.stopped) == 2 and m.sessions == {}


# --- real adapters with fake SDK / docker ---------------------------------------


class FakeSdk:
    class Area:
        US = "us"

    def __init__(self):
        self.calls = []
        sdk = self

        class Agent:
            def __init__(self, **kw):
                sdk.calls.append(("Agent", kw))

            def with_stt(self, x):
                return self

            def with_llm(self, x):
                sdk.calls.append(("llm", x))
                return self

            def with_tts(self, x):
                return self

            def with_avatar(self, x):
                raise AssertionError("no-vendor route must not attach an avatar")

            def create_session(self, **kw):
                sdk.calls.append(("session", kw))
                return SimpleNamespace(start=lambda: "agent-77", say=lambda t: None, stop=lambda: None)

        self.Agent = Agent
        self.Agora = lambda **kw: SimpleNamespace()
        self.OpenAI = lambda **kw: kw
        self.DeepgramSTT = self.MiniMaxTTS = lambda **kw: kw


def test_launcher_builds_avatarless_agent_and_session():
    sdk = FakeSdk()
    creds = {"AGORA_APP_ID": "a", "AGORA_APP_CERTIFICATE": "c"}
    h = AgoraAgentLauncher(sdk, creds).start(cfg(greeting="hi"), "name1")
    assert h.agent_id == "agent-77"
    sess = [c for c in sdk.calls if c[0] == "session"][0][1]
    assert sess["agent_uid"] == "1" and sess["remote_uids"] == ["100"] and sess["channel"] == "ch"
    assert [c for c in sdk.calls if c[0] == "llm"][0][1]["greeting_message"] == "hi"
    build_no_avatar_agent(FakeSdk(), creds, cfg(), llm="managed")


def test_agent_handle_stop_is_idempotent():
    n = []
    h = AgoraAgentLauncher(FakeSdk(), {"AGORA_APP_ID": "a", "AGORA_APP_CERTIFICATE": "c"}).start(cfg(), "n")
    h._session.stop = lambda: n.append(1)
    h.stop()
    h.stop()
    assert n == [1]


def test_token_minter_passes_int_uid():
    calls = []
    t = RtcTokenMinter("app", "cert", generate=lambda *a: calls.append(a) or "T").mint("ch", "2", 30)
    assert t == "T" and calls == [("app", "cert", "ch", 2, 1, 30)]


def test_docker_spawner_uses_envfile_and_removes_container():
    seen = {"run": []}

    def popen(args, **kw):
        seen["args"] = args
        return SimpleNamespace(poll=lambda: None)

    sp = DockerWorkerSpawner(popen=popen, run=lambda a, **kw: seen["run"].append(a), env_read_wait_s=0,
                             mounts=(("/h", "/c"),), image="img:amd64", platform="linux/amd64")  # fmt: skip
    sp.spawn({"AGORA_TOKEN": "sekret"}, "w1")
    assert "sekret" not in " ".join(seen["args"]) and "img:amd64" in seen["args"] and "/h:/c" in seen["args"]
    sp.stop("w1")
    assert seen["run"] == [["docker", "rm", "-f", "w1"]]


def test_live_m3_helpers():
    spec = importlib.util.spec_from_file_location("live_m3", Path(__file__).parent.parent / "scripts" / "live_m3.py")
    m3 = importlib.util.module_from_spec(spec)
    sys.modules["live_m3"] = m3
    spec.loader.exec_module(m3)
    log = "noise\nSUMMARY {'push_errors': {}, 'video_frames_published': 5, 'ojin_error': ''}\n"
    assert m3.parse_worker_summary(log)["video_frames_published"] == 5
    assert m3.parse_worker_summary("nothing") == {}
    out = m3.format_summary({"joined": True, "video": {"2": {"frames": 9, "fps": 22.0}}}, {}, Path("/nonexistent.mp4"))
    assert "9 frames, 22.0 fps" in out and "NOT WRITTEN" in out


# --- agent config and diagnostics -----------------------------------------------


class SalSdk(FakeSdk):
    def __init__(self):
        super().__init__()
        sdk, base = self, self.Agent

        class Agent(base):
            def with_sal(self, cfg):
                sdk.calls.append(("sal", cfg))
                return self

        self.Agent = Agent
        self.SalConfig = lambda **kw: kw


def test_speaker_lock_is_off_by_default_and_opt_in(monkeypatch):
    creds = {"AGORA_APP_ID": "a", "AGORA_APP_CERTIFICATE": "c"}
    monkeypatch.delenv("AGORA_SAL", raising=False)
    sdk = SalSdk()
    build_no_avatar_agent(sdk, creds, cfg())
    assert not [c for c in sdk.calls if c[0] == "sal"]  # 7 Dec: the lock shut a real user out
    monkeypatch.setenv("AGORA_SAL", "locking")
    sdk = SalSdk()
    build_no_avatar_agent(sdk, creds, cfg())
    assert [c for c in sdk.calls if c[0] == "sal"] == [("sal", {"sal_mode": "locking"})]


def test_agent_handle_history_reads_models_and_dicts():
    from ojin_agora_gateway.adapters import AgoraAgentHandle

    entry = SimpleNamespace(role="user", content="And what is Italy?", speech_start_ms=1796643933167, metadata={})
    h = AgoraAgentHandle(SimpleNamespace(get_history=lambda: SimpleNamespace(contents=[entry])), "id")
    assert h.history() == [{"role": "user", "content": "And what is Italy?", "speech_start_ms": 1796643933167}]
    h = AgoraAgentHandle(
        SimpleNamespace(get_history=lambda: {"contents": [{"role": "assistant", "content": "Hi"}]}), "i"
    )
    assert h.history() == [{"role": "assistant", "content": "Hi", "speech_start_ms": None}]


class HistoryAgent(FakeAgent):
    def __init__(self, entries=None, fail=False):
        super().__init__()
        self.entries, self.fail, self.order = entries or [], fail, []

    def history(self):
        self.order.append("history")
        if self.fail:
            raise RuntimeError("404")
        return self.entries

    def stop(self):
        self.order.append("stop")
        super().stop()


def test_stop_logs_agent_history_before_stopping_the_agent(caplog):
    from ojin_agora_gateway.manager import format_history_entry

    heard = {"role": "user", "content": "What is the capital of France?", "speech_start_ms": 1796643905042}
    agent = HistoryAgent([heard, {"role": "assistant", "content": "Paris.", "speech_start_ms": None}])
    m, _, _ = make(launcher=SimpleNamespace(start=lambda c, n: agent))
    s = m.create(cfg())
    with caplog.at_level("INFO", logger="ojin_agora_gateway"):
        assert m.stop(s.session_id) == []
    assert agent.order == ["history", "stop"]
    text = caplog.text
    assert "agent history, 2 entries" in text and "11:45:05.042 user: 'What is the capital of France?'" in text
    assert format_history_entry({"role": "assistant", "content": "Paris."}) == "--:--:-- assistant: 'Paris.'"


def test_history_failure_does_not_block_teardown():
    agent = HistoryAgent(fail=True)
    m, sp, _ = make(launcher=SimpleNamespace(start=lambda c, n: agent))
    s = m.create(cfg())
    assert m.stop(s.session_id) == [] and agent.stopped == 1 and sp.stopped == [s.worker_name]
