import importlib.util
import sys
from pathlib import Path

import pytest

_scripts = Path(__file__).parent.parent / "scripts"
sys.path.insert(0, str(_scripts))
_spec = importlib.util.spec_from_file_location("mint_rtc_token", _scripts / "mint_rtc_token.py")
mt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mt)

CREDS = {"AGORA_APP_ID": "app", "AGORA_APP_CERTIFICATE": "cert"}


def test_mints_publisher_token_for_uid_2_by_default():
    calls = []

    def gen(*args):
        calls.append(args)
        return "tok"

    assert mt.mint("chan", creds=CREDS, generate=gen) == "tok"
    assert calls == [("app", "cert", "chan", 2, 1, 600)]


def test_missing_credentials_names_only():
    with pytest.raises(SystemExit) as e:
        mt.mint("chan", creds={"AGORA_APP_ID": "secret-app"}, generate=lambda *a: "x")
    assert "AGORA_APP_CERTIFICATE" in str(e.value) and "secret-app" not in str(e.value)
