"""Offline check of the browser demo: starts the demo server with a fake manager (no Docker, no Agora, no Ojin) and
checks that the page loads, calls the API and never subscribes to or renders uid 1.

    uv run python scripts/check_demo.py

Uses Playwright when it is importable (page runs in Chromium against a stub Agora SDK). Otherwise it runs the page's own
inline script in Node (fake DOM, fake SDK) against the real local server; if Node is missing too it only checks that the
page is served and that the script keeps the uid-2-only rule. Exit code 0 means every available check passed.
"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import httpx  # noqa: E402
import uvicorn  # noqa: E402

from ojin_agora_gateway.demo_server import create_app  # noqa: E402
from ojin_agora_gateway.manager import SessionManager  # noqa: E402

FAKE_OJIN_KEY = "fake-ojin-key-DO-NOT-LEAK"
FAKE_CERT = "fake-app-certificate-DO-NOT-LEAK"
FAKE_RTC_TOKEN = "fake-rtc-token-for-uid-100"
HARNESS = ROOT / "tests" / "fixtures" / "page_harness.js"
INDEX = ROOT / "demo" / "index.html"


class FakeAgent:
    agent_id = "fake-agent"

    def __init__(self):
        self.stopped = 0

    def say(self, text):
        pass

    def stop(self):
        self.stopped += 1


class FakeLauncher:
    def __init__(self, fail=False):
        self.fail, self.agents = fail, []

    def start(self, cfg, name):
        if self.fail:
            raise RuntimeError(f"agora said no, key {cfg.ojin_api_key} cert {FAKE_CERT}")  # must never reach a client
        self.agents.append(FakeAgent())
        return self.agents[-1]


class FakeMinter:
    def __init__(self):
        self.calls = []

    def mint(self, channel, uid, ttl_s):
        self.calls.append((channel, uid, ttl_s))
        return FAKE_RTC_TOKEN if uid == "100" else f"worker-token-{uid}"


class FakeSpawner:
    def __init__(self):
        self.spawned, self.stopped, self.alive, self.exit_code = [], [], True, 0

    def spawn(self, env, name):
        self.spawned.append((env, name))
        return SimpleNamespace(poll=lambda: None if self.alive else self.exit_code)

    def stop(self, name):
        self.stopped.append(name)


def make_fake_app(*, fail_launch=False, static_dir=ROOT / "demo"):
    spawner, launcher, minter = FakeSpawner(), FakeLauncher(fail=fail_launch), FakeMinter()
    mgr = SessionManager(app_id="a" * 32, launcher=launcher, minter=minter, spawner=spawner)
    app = create_app(manager=mgr, minter=minter, ojin_api_key=FAKE_OJIN_KEY, face_id="face", static_dir=static_dir)
    return app, SimpleNamespace(manager=mgr, spawner=spawner, launcher=launcher, minter=minter)


@contextmanager
def serve(app):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            httpx.get(base + "/api/health", timeout=1)
            break
        except httpx.HTTPError:
            time.sleep(0.1)
    try:
        yield base
    finally:
        server.should_exit = True
        t.join(timeout=10)


def check_static(base: str) -> list[str]:
    errs = []
    page = httpx.get(base + "/")
    if page.status_code != 200 or "Ojin avatar demo" not in page.text:
        errs.append("page did not load")
    if 'const PLAY_UID = "2"' not in page.text:
        errs.append("PLAY_UID guard missing")
    if "subscribeAll" in page.text or "autoplay" in page.text.lower():
        errs.append("page subscribes or plays everything")
    sdk = httpx.get(base + "/vendor/AgoraRTC_N-4.24.9.js")
    if sdk.status_code != 200:
        errs.append("vendored SDK not served")
    return errs


def check_node(base: str) -> tuple[list[str], dict]:
    out = subprocess.run(["node", str(HARNESS), str(INDEX), base], capture_output=True, text=True, timeout=60)
    if out.returncode != 0:
        return [f"node harness failed: {out.stderr[-400:]}"], {}
    r = json.loads(out.stdout.strip().splitlines()[-1])
    errs = []
    if r["joined"] != {"app": "a" * 32, "ch": r["joined"]["ch"], "uid": 100} or not r["joined"]["ch"].startswith(
        "ojin-demo-"
    ):
        errs.append(f"join wrong: {r['joined']}")
    if r["published"] != 1:
        errs.append("microphone not published")
    if any(s["uid"] != "2" for s in r["subscribed"]) or {s["type"] for s in r["subscribed"]} != {"audio", "video"}:
        errs.append(f"subscribed wrong: {r['subscribed']}")
    if any(p["uid"] != 2 for p in r["played"]) or not r["played"]:
        errs.append(f"played wrong: {r['played']}")
    if "uids present: 1, 2" not in r["live"]["debug"]:
        errs.append("debug panel does not list uids")
    if r["live"]["waking"] != "none":
        errs.append("waking indicator still shown after first frame")
    if r["stopCalls"] != 1 or not r["left"] or r["error"]:
        errs.append(f"stop/cleanup wrong: {r}")
    return errs, r


STUB_SDK = """
window.__log = {subscribed: [], played: []};
const mk = (kind, uid) => ({
  play: (t) => window.__log.played.push({kind, uid}), on() {}, getStats: () => ({receiveFrameRate: 25}),
  stop() {}, close() {},
});
const handlers = {};
const arrive = async () => {
  for (const uid of [1, 2]) {
    const u = {uid};
    handlers['user-joined'](u);
    for (const t of ['audio', 'video']) await handlers['user-published'](u, t);
  }
};
window.AgoraRTC = {
  createClient: () => ({
    remoteUsers: [], on: (n, f) => { handlers[n] = f; },
    join: async () => { setTimeout(arrive, 200); },
    publish: async () => {}, leave: async () => {},
    subscribe: async (u, t) => {
      window.__log.subscribed.push({uid: String(u.uid), type: t});
      u[t + 'Track'] = mk(t, u.uid);
    },
  }),
  createMicrophoneAudioTrack: async () => mk('mic', 100),
};
"""


def check_playwright(base: str) -> list[str]:
    from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]

    errs = []
    with sync_playwright() as p:
        b = p.chromium.launch()
        page = b.new_page()
        page.route(
            "**/vendor/AgoraRTC_N-4.24.9.js", lambda route: route.fulfill(body=STUB_SDK, content_type="text/javascript")
        )
        page.goto(base + "/")
        page.click("#start")
        page.wait_for_function("window.__log && window.__log.played.length >= 2", timeout=10000)
        log = page.evaluate("window.__log")
        if any(s["uid"] != "2" for s in log["subscribed"]) or any(x["uid"] != 2 for x in log["played"]):
            errs.append(f"uid 1 was subscribed or played: {log}")
        page.click("#stop")
        b.close()
    return errs


def main() -> int:
    app, _ = make_fake_app()
    with serve(app) as base:
        errs = check_static(base)
        try:
            import playwright  # noqa: F401

            mode = "playwright"
            errs += check_playwright(base)
        except ImportError:
            if shutil.which("node"):
                mode = "node-harness"
                errs += check_node(base)[0]
            else:
                mode = "static-only"
    print(f"mode: {mode}")
    for e in errs:
        print("FAIL:", e)
    print("OK" if not errs else "FAILED")
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main())
