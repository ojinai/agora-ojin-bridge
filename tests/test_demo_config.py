"""The face is required from env (no default); the endpoint is optional and passed to the worker only when set."""

import importlib.util
import sys
from pathlib import Path

import pytest

_scripts = Path(__file__).parent.parent / "scripts"
sys.path.insert(0, str(_scripts))
_spec = importlib.util.spec_from_file_location("live_m3", _scripts / "live_m3.py")
m3 = importlib.util.module_from_spec(_spec)
sys.modules["live_m3"] = m3
_spec.loader.exec_module(m3)


def test_face_is_required():
    with pytest.raises(ValueError, match="OJIN_FACE_CONFIG_ID"):
        m3.face_id({})


def test_face_can_be_overridden():
    assert m3.face_id({"OJIN_FACE_CONFIG_ID": "my-face"}) == "my-face"


def test_ws_url_is_passed_to_the_worker_only_when_set():
    assert "OJIN_WS_URL" not in m3.worker_env({})
    assert m3.worker_env({"OJIN_WS_URL": "wss://example.test/realtime"})["OJIN_WS_URL"] == "wss://example.test/realtime"
