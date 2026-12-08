import json

from fastapi.testclient import TestClient

from ojin_agora_gateway.capture import create_capture_app
from ojin_agora_gateway.redact import mask, redact_text


def lines(p):
    return [json.loads(x) for x in p.read_text().splitlines()]


def test_any_method_and_path_logged_and_redacted(tmp_path):
    log = tmp_path / "c.jsonl"
    c = TestClient(create_capture_app(log))
    payload = {
        "avatar_id": "a1",
        "agora_token": "supersecrettoken",
        "nested": {"api_key": "abcdefgh"},
    }
    r = c.post(
        "/v1/agora/whatever/deep?token=querysecret&x=1",
        json=payload,
        headers={
            "Authorization": "Bearer abcdefghijkl",
            "x-api-key": "zzzz-long-key",
            "x-other": "ok",
        },
    )
    assert r.status_code == 200 and r.json() == {}
    for m in ("GET", "PUT", "DELETE", "PATCH"):
        assert c.request(m, "/any").status_code == 200
    recs = lines(log)
    assert len(recs) == 5
    first = recs[0]
    assert first["method"] == "POST" and first["path"] == "/v1/agora/whatever/deep"
    assert first["headers"]["authorization"] == "Bear***"
    assert first["headers"]["x-api-key"] == "zzzz***"
    assert first["headers"]["x-other"] == "ok"
    assert first["query"] == {"token": ["quer***"], "x": ["1"]}
    assert first["body_json"]["agora_token"] == "supe***"
    assert first["body_json"]["nested"]["api_key"] == "abcd***"
    assert first["body_json"]["avatar_id"] == "a1"
    assert "supersecrettoken" not in log.read_text()


def test_configurable_reply_and_bounded_body(tmp_path):
    log = tmp_path / "c.jsonl"
    c = TestClient(create_capture_app(log, reply={"ok": True}, max_body=100))
    r = c.post("/x", content=b'{"api_key": "' + b"A" * 500 + b'"}')
    assert r.json() == {"ok": True}
    rec = lines(log)[0]
    assert rec["body_truncated"] is True and rec["body_bytes"] == 100
    assert rec["body_json"] is None
    assert "AAAAAAAA" not in rec["body_text"]
    assert len(rec["body_text"]) <= 1024


def test_non_json_body_text_redacted(tmp_path):
    log = tmp_path / "c.jsonl"
    c = TestClient(create_capture_app(log))
    c.post("/x", content=b"api_key=secretvalue&a=b")
    assert "secretvalue" not in lines(log)[0]["body_text"]


def test_mask_short_values_fully_hidden():
    assert mask("abcd") == "***" and mask("abcde") == "abcd***"
    assert redact_text("token: abcdefgh") == "token: abcd***"
