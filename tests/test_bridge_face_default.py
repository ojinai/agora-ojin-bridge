import pytest

from ojin_agora_gateway import bridge_worker as bw
from ojin_agora_gateway.worker import WorkerConfig


class _Stop(Exception):
    pass


def _cfg(**kw):
    return WorkerConfig(app_id="a", token="t", channel="c", uid="2", ojin_api_key="k", **kw)


def _run(cfg):
    seen = {}

    def factory():
        seen["ok"] = True
        raise _Stop

    class Sdk:
        base = object()

    with pytest.raises(AttributeError):  # the fake SDK is incomplete: we got past the face check
        bw.run_bridge(cfg, sdk=Sdk(), client_factory=factory)


def test_face_given_passes_the_face_check():
    _run(_cfg(ojin_face_config_id="face-1"))  # reaches the SDK (so passed the face check)


def test_default_endpoint_is_production():
    assert (
        WorkerConfig.from_env(
            {"AGORA_APP_ID": "a", "AGORA_TOKEN": "t", "AGORA_CHANNEL": "c", "AGORA_UID": "2"}
        ).ojin_ws_url
        == "wss://models.ojin.ai/realtime"
    )


def test_missing_face_raises():
    class Sdk:
        base = object()

    with pytest.raises(ValueError, match="OJIN_FACE_CONFIG_ID"):
        bw.run_bridge(_cfg(), sdk=Sdk(), client_factory=lambda: None)
