import importlib.util
import json
import shutil
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("check_demo", ROOT / "scripts" / "check_demo.py")
cd = importlib.util.module_from_spec(spec)
sys.modules["check_demo"] = cd
spec.loader.exec_module(cd)


def client(**kw):
    app, fakes = cd.make_fake_app(**kw)
    return TestClient(app), fakes


def test_start_returns_only_what_the_browser_needs():
    c, f = client()
    r = c.post("/api/session")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"session_id", "app_id", "channel", "uid", "token", "expires_in_s", "uids"}
    assert body["uid"] == 100 and body["token"] == cd.FAKE_RTC_TOKEN and body["expires_in_s"] == 600
    assert body["uids"] == {"agent": 1, "avatar": 2, "user": 100, "play": 2}
    assert body["channel"].startswith("ojin-demo-")
    assert (body["channel"], "100", 600) in f.minter.calls
    # worker and agent were started for the same channel; the agent listens to uid 100
    env, _ = f.spawner.spawned[0]
    assert env["AGORA_CHANNEL"] == body["channel"] and env["AGORA_UID"] == "2"


def test_no_secret_reaches_the_browser():
    c, f = client()
    r = c.post("/api/session")
    sid = r.json()["session_id"]
    seen = [r.text, c.get("/api/health").text, c.post(f"/api/session/{sid}/stop").text, c.get("/").text]
    # the worker token and the Ojin key go to the container only
    for text in seen:
        assert cd.FAKE_OJIN_KEY not in text and cd.FAKE_CERT not in text and "worker-token" not in text
    # the only token in a response is the RTC token for uid 100
    assert json.loads(r.text)["token"] == cd.FAKE_RTC_TOKEN


def test_launch_failure_does_not_echo_the_error_and_cleans_up():
    c, f = client(fail_launch=True)
    r = c.post("/api/session")
    assert r.status_code == 502
    assert cd.FAKE_OJIN_KEY not in r.text and cd.FAKE_CERT not in r.text and "agora said no" not in r.text
    assert f.spawner.stopped == [f.spawner.spawned[0][1]]  # worker rolled back
    assert c.get("/api/health").json()["busy"] is False


def test_second_session_is_refused():
    c, f = client()
    assert c.post("/api/session").status_code == 200
    r = c.post("/api/session")
    assert r.status_code == 409
    assert len(f.spawner.spawned) == 1
    assert c.get("/api/health").json()["busy"] is True


def test_stop_cleans_up_and_allows_a_new_session():
    c, f = client()
    sid = c.post("/api/session").json()["session_id"]
    r = c.post(f"/api/session/{sid}/stop")
    assert r.status_code == 200 and r.json() == {"stopped": True, "failed_steps": []}
    assert f.launcher.agents[0].stopped == 1 and len(f.spawner.stopped) == 1
    assert c.get("/api/health").json()["busy"] is False
    assert c.post(f"/api/session/{sid}/stop").status_code == 404
    assert c.post("/api/session").status_code == 200


def test_dead_worker_is_reaped_so_the_demo_is_not_stuck():
    c, f = client()
    c.post("/api/session")
    f.spawner.alive = False
    assert c.get("/api/health").json()["busy"] is False
    assert f.launcher.agents[0].stopped == 1


def test_everything_stops_on_exit():
    app, f = cd.make_fake_app()
    with TestClient(app) as c:
        c.post("/api/session")
        assert f.manager.sessions
    assert not f.manager.sessions
    assert f.launcher.agents[0].stopped == 1 and len(f.spawner.stopped) == 1


def test_foreign_host_header_is_rejected():
    c, _ = client()
    assert c.get("/api/health", headers={"host": "evil.example"}).status_code == 403
    assert c.get("/api/health", headers={"host": "127.0.0.1:8765"}).status_code == 200


def test_page_follows_the_uid_2_only_rule():
    html = (ROOT / "demo" / "index.html").read_text()
    assert 'const PLAY_UID = "2"' in html
    assert html.count(".play(") == 2  # video and audio, both inside onPublished behind the PLAY_UID guard
    assert html.index("!== PLAY_UID") < html.index(".subscribe(") < html.index(".play(")
    assert "vendor/AgoraRTC_N-4.24.9.js" in html and "http" not in html.split("<script")[1].split(">")[0]


def test_vendored_sdk_present():
    assert (ROOT / "demo" / "vendor" / "AgoraRTC_N-4.24.9.js").stat().st_size > 100_000


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_page_logic_in_node_never_subscribes_or_plays_uid_1():
    app, _ = cd.make_fake_app()
    with cd.serve(app) as base:
        errs, result = cd.check_node(base)
    assert errs == []
    assert {s["uid"] for s in result["subscribed"]} == {"2"}
