import argparse
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_spec = importlib.util.spec_from_file_location(
    "capture_run", Path(__file__).parent.parent / "scripts" / "capture_run.py"
)
cr = importlib.util.module_from_spec(_spec)
sys.modules["capture_run"] = cr
_spec.loader.exec_module(cr)

CREDS = {
    "AGORA_APP_ID": "appid1234567890",
    "AGORA_APP_CERTIFICATE": "cert1234567890",
    "OPENROUTER_API_KEY": "sk-or-v1-abcdef",
}


def ns(**kw):
    d = {"tunnel_url": None, "start_tunnel": False, "log": "x.jsonl", "llm": "openrouter"}
    d.update(kw)
    return argparse.Namespace(**d)


class FakeSession:
    def __init__(self, fail_start=False, log=None):
        self.id = "agent-1"
        self.stopped = False
        self.fail_start = fail_start
        self.log = log

    def start(self):
        if self.fail_start:
            raise RuntimeError("boom")
        if self.log:
            rec = {
                "ts": 1,
                "method": "POST",
                "path": "/vendor",
                "query": {},
                "headers": {"x-api-key": "capt***"},
                "body_json": {"avatar_id": "ojin-test", "agora_token": "tok1***"},
                "body_text": None,
                "body_bytes": 40,
                "body_truncated": False,
            }
            with self.log.open("a") as f:
                f.write(json.dumps(rec) + "\n")
        return "agent-1"

    def stop(self):
        self.stopped = True


def fake_sdk(session):
    created = {}

    class Agent:
        def __init__(self, **kw):
            pass

        def with_stt(self, v):
            return self

        with_llm = with_tts = with_avatar = with_stt

        def create_session(self, **kw):
            created.update(kw)
            return session

    sdk = SimpleNamespace(
        Agora=lambda **kw: object(),
        Area=SimpleNamespace(US="us"),
        Agent=Agent,
        OpenAI=lambda **kw: kw,
        DeepgramSTT=lambda **kw: kw,
        MiniMaxTTS=lambda **kw: kw,
        GenericAvatar=lambda **kw: created.setdefault("avatar", kw),
    )
    return sdk, created


class FakeStub:
    def __init__(self, path):
        self.stopped = False

    def start(self):
        pass

    def stop(self):
        self.stopped = True


def test_refuses_without_approval(tmp_path):
    sdk, _ = fake_sdk(FakeSession())
    with pytest.raises(cr.Refused, match="AGORA_CAPTURE_APPROVED"):
        cr.run_live(ns(tunnel_url="https://a.example", log=str(tmp_path / "l")), cr.Plan("c"), CREDS, sdk, environ={})


def test_refuses_without_tunnel(tmp_path):
    sdk, _ = fake_sdk(FakeSession())
    with pytest.raises(cr.Refused, match="tunnel"):
        cr.run_live(ns(log=str(tmp_path / "l")), cr.Plan("c"), CREDS, sdk, environ={"AGORA_CAPTURE_APPROVED": "yes"})


def test_main_live_refuses_without_env(monkeypatch, capsys):
    monkeypatch.delenv("AGORA_CAPTURE_APPROVED", raising=False)
    assert cr.main(["--live", "--start-tunnel"]) == 2
    assert "refusing" in capsys.readouterr().err


def test_dry_run_masks_and_starts_nothing(capsys, monkeypatch):
    monkeypatch.setattr(cr, "load_secrets", lambda names, path=None: {n: CREDS[n] for n in names})
    assert cr.main([]) == 0
    out = capsys.readouterr().out
    for v in CREDS.values():
        assert v not in out
    assert "DRY RUN" in out and "cloudflared tunnel --url http://localhost:8080" in out


def test_masking_in_config_and_record():
    cfg = json.dumps(cr.masked_config(cr.Plan("c"), CREDS))
    for v in CREDS.values():
        assert v not in cfg
    rec = {
        "method": "POST",
        "path": "/vendor",
        "headers": {},
        "body_json": {"api_key": "secretvalue123", "a": 1},
        "body_bytes": 9,
    }
    text = cr.format_record(rec)
    assert "secretvalue123" not in text and "secr***" in text and "['a', 'api_key']" in text


def test_parse_tunnel_url():
    line = "2026 INF |  https://quick-fox-12.trycloudflare.com  |"
    assert cr.parse_tunnel_url(line) == "https://quick-fox-12.trycloudflare.com"
    assert cr.parse_tunnel_url("INF api.trycloudflare.com is the service") is None


def test_start_tunnel_parses_url_and_cleans_when_missing():
    class P:
        def __init__(self, lines):
            self.stderr = iter(lines)
            self.terminated = False

        def poll(self):
            return None if not self.terminated else 0

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=None):
            pass

    proc, url = cr.start_tunnel(lambda *a, **k: P(["noise\n", "https://abc-def.trycloudflare.com\n"]), timeout=3)
    assert url == "https://abc-def.trycloudflare.com"
    p2 = P(["nothing\n"])
    with pytest.raises(RuntimeError):
        cr.start_tunnel(lambda *a, **k: p2, timeout=0.5)
    assert p2.terminated


def test_live_captures_and_always_cleans_up(tmp_path):
    log = tmp_path / "c.jsonl"
    sess = FakeSession(log=log)
    sdk, created = fake_sdk(sess)
    stubs = []
    lines = []
    stub_factory = lambda p: stubs.append(FakeStub(p)) or stubs[-1]  # noqa: E731
    recs = cr.run_live(
        ns(tunnel_url="https://t.example", log=str(log)),
        cr.Plan("c"),
        CREDS,
        sdk,
        environ={"AGORA_CAPTURE_APPROVED": "yes"},
        stub_factory=stub_factory,
        wait_s=3,
        out=lines.append,
    )
    assert len(recs) == 1 and sess.stopped and stubs[0].stopped
    assert created["avatar"]["api_base_url"] == "https://t.example/vendor"
    assert created["avatar"]["avatar_id"] == "ojin-test"
    assert created["idle_timeout"] == 60
    assert "tok1***" in "\n".join(lines)


def test_cleanup_on_error(tmp_path):
    sess = FakeSession(fail_start=True)
    sdk, _ = fake_sdk(sess)
    stubs = []
    stub_factory = lambda p: stubs.append(FakeStub(p)) or stubs[-1]  # noqa: E731

    class P:
        stderr = iter(["https://zz-top.trycloudflare.com\n"])
        terminated = False

        def poll(self):
            return None

        def terminate(self):
            P.terminated = True

        def wait(self, timeout=None):
            pass

    with pytest.raises(RuntimeError, match="boom"):
        cr.run_live(
            ns(start_tunnel=True, log=str(tmp_path / "l")),
            cr.Plan("c"),
            CREDS,
            sdk,
            environ={"AGORA_CAPTURE_APPROVED": "yes"},
            popen=lambda *a, **k: P(),
            stub_factory=stub_factory,
            wait_s=1,
            out=lambda s: None,
        )
    assert P.terminated and stubs[0].stopped


def test_stop_scenario_stops_after_run_and_tail(tmp_path):
    log = tmp_path / "c.jsonl"
    sess = FakeSession(log=log)
    sdk, _ = fake_sdk(sess)
    events = []
    orig_stop = sess.stop
    sess.stop = lambda: (events.append("stop"), orig_stop())
    stubs = []
    cr.run_live(
        ns(tunnel_url="https://t.example", log=str(log), scenario="stop"),
        cr.Plan("c"),
        CREDS,
        sdk,
        environ={"AGORA_CAPTURE_APPROVED": "yes"},
        stub_factory=lambda p: stubs.append(FakeStub(p)) or stubs[-1],
        timings=(2, 0.2, 0.2),
        out=lambda s: events.append(s),
    )
    assert sess.stopped and stubs[0].stopped
    assert events.count("stop") == 1  # stopped once, not again in finally
    assert any("stopping the agent now" in str(e) for e in events)


def test_idle_scenario_sets_small_avatar_timeout_and_logs(tmp_path):
    log = tmp_path / "c.jsonl"
    sess = FakeSession(log=log)
    sdk, created = fake_sdk(sess)
    recs = cr.run_live(
        ns(tunnel_url="https://t.example", log=str(log), scenario="idle"),
        cr.Plan("c"),
        CREDS,
        sdk,
        environ={"AGORA_CAPTURE_APPROVED": "yes"},
        stub_factory=lambda p: FakeStub(p),
        idle_total_s=0.6,
        out=lambda s: None,
    )
    assert len(recs) == 1 and sess.stopped
    assert created["avatar"]["additional_params"] == {"activity_idle_timeout": 10}


def test_build_agent_idle_timeout_only_when_set():
    sdk, created = fake_sdk(FakeSession())
    cr.build_agent(sdk, CREDS, cr.Plan("c"))
    assert "additional_params" not in created["avatar"]


def test_stub_returns_start_reply_and_relative_time(tmp_path):
    from fastapi.testclient import TestClient

    from ojin_agora_gateway.capture import create_capture_app

    log = tmp_path / "c.jsonl"
    c = TestClient(create_capture_app(log, {}, start_reply=cr.START_REPLY))
    assert c.post("/vendor/session/start", json={"x": 1}).json() == cr.START_REPLY
    assert c.delete("/vendor/session/sess_capture").json() == {}
    recs = [json.loads(x) for x in log.read_text().splitlines()]
    assert recs[0]["t_rel_s"] == 0 and recs[1]["t_rel_s"] >= 0
    assert recs[0]["answered"] == cr.START_REPLY


def test_default_secrets_file_is_the_repo_dotenv_not_a_personal_path():
    assert cr.SECRETS_FILE.name == ".env"
    assert cr.SECRETS_FILE.parent == Path(__file__).parent.parent
