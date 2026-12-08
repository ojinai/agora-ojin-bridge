import logging

from conftest import AUTH, FIXTURE, GOOD_KEY

START = "/session/start"


def test_fixture_headers_match_observed_contract():
    assert set(FIXTURE["headers"]) >= {"x-api-key", "content-type", "user-agent"}


def test_real_captured_request_starts_a_session(client, parts):
    r = client.post(START, json=FIXTURE["body"], headers=FIXTURE["headers"])
    assert r.status_code == 200
    out = r.json()
    assert out["status"] == "started" and out["session_id"].startswith("sess_")
    ctx = parts[2].started[0]
    assert ctx.ojin_face_config_id == "face-config-uuid-1"
    assert (ctx.app_id, ctx.channel, ctx.uid, ctx.agora_agent_id) == (
        "0" * 32,
        "dummy-channel",
        "2",
        "dummy-agent-id-0001",
    )
    assert ctx.session_id == out["session_id"]
    assert (ctx.quality, ctx.video_encoding) == ("high", "H264")


def test_unknown_fields_tolerated(client, body):
    body["new_field"] = {"a": 1}
    body["agora_settings"]["extra"] = 1
    assert client.post(START, json=body, headers=AUTH).status_code == 200


def test_missing_and_wrong_key_rejected_without_echo(client, parts, body):
    assert client.post(START, json=body).status_code == 401
    r = client.post(START, json=body, headers={"x-api-key": "nope-secret"})
    assert r.status_code == 401 and "nope-secret" not in r.text
    assert client.post(START, json=body, headers={"authorization": f"Bearer {GOOD_KEY}"}).status_code == 401
    assert parts[2].started == []


def test_auth_backend_failure_is_503_not_401(client, parts, body):
    parts[0].fail = True
    assert client.post(START, json=body, headers=AUTH).status_code == 503


def test_unknown_avatar_is_404_and_resolver_failure_is_503(client, parts, body):
    body["avatar_id"] = "other"
    assert client.post(START, json=body, headers=AUTH).status_code == 404
    parts[1].fail = True
    assert client.post(START, json=body, headers=AUTH).status_code == 503


def test_starter_failure_is_502_and_frees_the_slot(client, parts, body):
    parts[2].fail = True
    assert client.post(START, json=body, headers=AUTH).status_code == 502
    parts[2].fail = False
    assert client.post(START, json=body, headers=AUTH).status_code == 200


def test_validation_rejects_bad_input(client, body):
    patches = [
        {"avatar_id": ""},
        {"avatar_id": "x" * 129},
        {"quality": "ultra"},
        {"video_encoding": "AV1"},
        {"version": "1"},
        {"area": "global"},
        {"activity_idle_timeout": 5},
        {"activity_idle_timeout": 99999},
        {"activity_idle_timeout": "120"},
        {"agora_agent_id": ""},
        {"agora_settings": {**FIXTURE["body"]["agora_settings"], "uid": 2}},
        {"agora_settings": {**FIXTURE["body"]["agora_settings"], "app_id": "short"}},
        {"agora_settings": {**FIXTURE["body"]["agora_settings"], "token": "t" * 3000}},
        {"agora_settings": {**FIXTURE["body"]["agora_settings"], "channel": ""}},
    ]
    for patch in patches:
        r = client.post(START, json={**body, **patch}, headers=AUTH)
        assert r.status_code == 422, patch
        assert r.json()["error"]["code"] == "invalid_request"
        assert "dummy-rtc-token" not in r.text
    for missing in ("avatar_id", "agora_settings", "agora_agent_id"):
        assert client.post(START, json={k: v for k, v in body.items() if k != missing}, headers=AUTH).status_code == 422
    assert client.post(START, content=b"not json", headers=AUTH).status_code == 422


def test_oversized_body_rejected(client, body):
    body["padding"] = "x" * 20000
    assert client.post(START, json=body, headers=AUTH).status_code == 413


def test_one_session_at_a_time(client, body):
    assert client.post(START, json=body, headers=AUTH).status_code == 200
    assert client.post(START, json=body, headers=AUTH).status_code == 409


def test_inferred_stop_variants(client, parts, body):
    sid = client.post(START, json=body, headers=AUTH).json()["session_id"]
    assert client.post("/session/stop").status_code == 401
    assert client.post("/session/stop/nope", headers=AUTH).status_code == 404
    assert client.delete(f"/session/{sid}", headers=AUTH).status_code == 200
    assert parts[2].stopped == [sid]
    # nothing active: tolerant 200
    assert client.post("/session/stop", headers=AUTH).json() == {"status": "no_active_session"}
    sid = client.post(START, json=body, headers=AUTH).json()["session_id"]
    assert client.post("/session/stop", headers=AUTH).json()["session_id"] == sid
    sid = client.post(START, json=body, headers=AUTH).json()["session_id"]
    assert client.post(f"/session/stop/{sid}", headers=AUTH).status_code == 200
    sid = client.post(START, json=body, headers=AUTH).json()["session_id"]
    assert client.delete("/session/stop", headers=AUTH).status_code == 200
    assert len(parts[2].stopped) == 4


async def test_stop_requires_the_same_key(parts):
    _, _, _, registry, _ = parts

    async def begin():
        return "s"

    await registry.start("key-a-123456", begin)
    from ojin_agora_gateway.sessions import UnknownSession

    try:
        await registry.stop("s", "key-b-123456")
    except UnknownSession:
        pass
    else:
        raise AssertionError("other key must not stop the session")


async def test_idle_timeout_stops_and_frees(parts):
    _, _, starter, registry, clock = parts

    async def begin():
        return "s1"

    await registry.start("k", begin)
    clock.now += 119
    assert await registry.expire_idle() is False
    clock.now += 1
    assert await registry.expire_idle() is True
    assert starter.stopped == ["s1"]
    assert registry.active_session_id is None


async def test_touch_postpones_idle(parts):
    _, _, _, registry, clock = parts

    async def begin():
        return "s1"

    await registry.start("k", begin)
    clock.now += 100
    registry.touch("s1", "k")
    clock.now += 100
    assert await registry.expire_idle() is False


def test_idle_timeout_comes_from_request(client, parts, body):
    body["activity_idle_timeout"] = 30
    sid = client.post(START, json=body, headers=AUTH).json()["session_id"]
    parts[4].now += 29
    assert client.post(START, json=body, headers=AUTH).status_code == 409
    parts[4].now += 1
    assert client.post(START, json=body, headers=AUTH).status_code == 200
    assert parts[2].stopped == [sid]


def test_no_secrets_in_logs(client, parts, body, caplog):
    caplog.set_level(logging.DEBUG)
    client.post(START, json=body, headers=AUTH)
    client.post("/session/stop", headers=AUTH)
    parts[1].fail = True
    client.post(START, json={**body, "avatar_id": "x"}, headers=AUTH)
    text = caplog.text
    assert GOOD_KEY not in text and "dummy-rtc-token-not-real" not in text
