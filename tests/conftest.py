import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ojin_agora_gateway.ports import StartContext
from ojin_agora_gateway.sessions import SessionRegistry
from ojin_agora_gateway.vendor import Deps, create_vendor_app

GOOD_KEY = "ojin-test-key-1234567890"


class MockKeys:
    def __init__(self):
        self.fail = False

    async def validate(self, api_key):
        if self.fail:
            raise RuntimeError("auth backend down")
        return api_key == GOOD_KEY


class MockFaces:
    def __init__(self):
        self.fail = False
        self.mapping = {"ojin-test": "face-config-uuid-1"}

    async def resolve(self, api_key, avatar_id):
        if self.fail:
            raise RuntimeError("resolver down")
        return self.mapping.get(avatar_id)


class MockStarter:
    def __init__(self):
        self.started: list[StartContext] = []
        self.stopped: list[str] = []
        self.fail = False

    async def start(self, ctx):
        if self.fail:
            raise RuntimeError("worker spawn failed")
        self.started.append(ctx)

    async def stop(self, session_id):
        self.stopped.append(session_id)


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def parts():
    clock = FakeClock()
    keys, faces, starter = MockKeys(), MockFaces(), MockStarter()
    registry = SessionRegistry(starter, idle_timeout_s=120, clock=clock)
    return keys, faces, starter, registry, clock


@pytest.fixture
def client(parts):
    keys, faces, starter, registry, _ = parts
    app = create_vendor_app(Deps(keys, faces, starter, registry))
    with TestClient(app) as c:
        yield c


FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "session_start_request.json").read_text())


@pytest.fixture
def body():
    return json.loads(json.dumps(FIXTURE["body"]))


AUTH = {"x-api-key": GOOD_KEY}
