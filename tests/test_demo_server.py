import importlib.util
import json
import shutil
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ojin_agora_gateway.demo_server import OJIN_FAILED_MESSAGE, WORKER_STOPPED_MESSAGE
from ojin_agora_gateway.manager import OJIN_FAILED_EXIT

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


def test_status_says_running_while_the_worker_lives():
    c, _ = client()
    sid = c.post("/api/session").json()["session_id"]
    assert c.get(f"/api/session/{sid}/status").json() == {"state": "running", "error": None}
    assert c.get("/api/session/nope/status").status_code == 404


def test_status_names_an_ojin_failure_without_secrets_and_keeps_the_session_for_stop():
    c, f = client()
    sid = c.post("/api/session").json()["session_id"]
    f.spawner.alive, f.spawner.exit_code = False, OJIN_FAILED_EXIT
    r = c.get(f"/api/session/{sid}/status")
    body = r.json()
    assert body["state"] == "ended" and body["error"] == OJIN_FAILED_MESSAGE
    assert cd.FAKE_OJIN_KEY not in r.text and cd.FAKE_CERT not in r.text and "worker-token" not in r.text
    assert c.post(f"/api/session/{sid}/stop").status_code == 200  # still there, so the page can stop it


def test_status_for_any_other_exit_is_a_generic_message():
    c, f = client()
    sid = c.post("/api/session").json()["session_id"]
    f.spawner.alive, f.spawner.exit_code = False, 137
    body = c.get(f"/api/session/{sid}/status").json()
    assert body == {"state": "ended", "error": WORKER_STOPPED_MESSAGE}


def test_worker_main_exits_with_the_ojin_failure_code(monkeypatch):
    from ojin_agora_gateway import bridge_worker, worker

    env = {"AGORA_APP_ID": "a", "AGORA_TOKEN": "t", "AGORA_CHANNEL": "c", "AGORA_UID": "2", "WORKER_MODE": "bridge"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(bridge_worker, "run_bridge", lambda cfg: {"ojin_gave_up": True})
    assert worker.main() == OJIN_FAILED_EXIT
    monkeypatch.setattr(bridge_worker, "run_bridge", lambda cfg: {"ojin_gave_up": False})
    assert worker.main() == 0


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_page_shows_the_ojin_failure_instead_of_waking_up_for_ever():
    import subprocess

    app, f = cd.make_fake_app()
    f.spawner.alive, f.spawner.exit_code = False, OJIN_FAILED_EXIT
    with cd.serve(app) as base:
        out = subprocess.run(
            ["node", str(cd.HARNESS), str(cd.INDEX), base, "worker-fails"], capture_output=True, text=True, timeout=60
        )
    assert out.returncode == 0, out.stderr[-400:]
    r = json.loads(out.stdout.strip().splitlines()[-1])
    assert OJIN_FAILED_MESSAGE in r["session"] and r["error"] == OJIN_FAILED_MESSAGE
    assert r["waking"] == "none" and r["stopCalls"] == 1 and r["left"] and r["startEnabled"]
    assert not f.manager.sessions  # the page stopped the session, so nothing is left running


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_page_shows_a_message_when_another_request_reaped_the_dead_session_first():
    import subprocess

    app, f = cd.make_fake_app()
    f.spawner.alive, f.spawner.exit_code = False, OJIN_FAILED_EXIT
    with cd.serve(app) as base:
        out = subprocess.run(
            ["node", str(cd.HARNESS), str(cd.INDEX), base, "session-reaped"], capture_output=True, text=True, timeout=60
        )
    assert out.returncode == 0, out.stderr[-400:]
    r = json.loads(out.stdout.strip().splitlines()[-1])
    assert "ended before the avatar appeared" in r["error"] and r["waking"] == "none" and r["startEnabled"]
