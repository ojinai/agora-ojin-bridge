"""Capture Agora's real avatar-vendor request contract.

Default is a dry run: prints the plan, calls nothing. `--live` starts the capture stub,
(optionally) a cloudflared tunnel and ONE Agora test agent, waits for the stub to log a
request, then always stops the agent and the tunnel. Secrets are read BY NAME from the
env-secrets file (never printed, never passed as arguments).

    AGORA_CAPTURE_APPROVED=yes uv run python scripts/capture_run.py --live --start-tunnel
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ojin_agora_gateway.capture import create_capture_app
from ojin_agora_gateway.redact import mask, redact_json

SECRETS_FILE = Path(os.environ.get("AGORA_ENV_SECRETS_FILE", str(Path(__file__).resolve().parent.parent / ".env")))
APPROVAL_VAR = "AGORA_CAPTURE_APPROVED"
STUB_PORT = 8080
OPENROUTER_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
TUNNEL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
MAX_PRINT_BODY = 2000
SCENARIOS = ("start", "stop", "idle")
START_REPLY = {"session_id": "sess_capture", "status": "started"}
# (seconds to wait for /session/start, keep running after it, keep stub up after stop)
STOP_TIMINGS = (30.0, 20.0, 20.0)
IDLE_TOTAL_S = 90.0
IDLE_AVATAR_TIMEOUT_S = 10

# Agora-managed vendors (no vendor key needed, SDK 2.15.0): Deepgram nova-2/nova-3 STT,
# MiniMax speech_2_6_turbo TTS, OpenAI gpt-4o-mini/gpt-4.1-mini/gpt-5-nano/gpt-5-mini LLM.
REQUIRED_ENV = ["AGORA_APP_ID", "AGORA_APP_CERTIFICATE"]
LLM_ENV = {"openrouter": ["OPENROUTER_API_KEY"], "managed": []}


class Refused(Exception):
    pass


def load_secrets(names: list[str], path: Path = SECRETS_FILE) -> dict[str, str]:
    """Return {name: value} for the requested names only (file first, then process env)."""
    found: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            line = line.removeprefix("export ")
            name, sep, value = line.partition("=")
            name = name.strip()
            if sep and name in names:
                found[name] = value.strip().strip("'\"")
    for n in names:
        if not found.get(n) and os.environ.get(n):
            found[n] = os.environ[n]
    return {k: v for k, v in found.items() if v}


@dataclass
class Plan:
    channel: str
    agent_uid: str = "1"
    avatar_uid: str = "2"
    remote_uids: list[str] = field(default_factory=lambda: ["100"])
    idle_timeout: int = 60
    expires_in: int = 300
    llm: str = "openrouter"
    llm_model: str = "openai/gpt-4o-mini"
    avatar_id: str = "ojin-test"
    avatar_idle_timeout: int | None = None  # GenericAvatar activity_idle_timeout (seconds)
    tunnel_url: str = "https://<tunnel>.trycloudflare.com"
    avatar_key: str = field(default_factory=lambda: "capture-" + secrets.token_hex(8))

    @property
    def api_base_url(self) -> str:
        return self.tunnel_url.rstrip("/") + "/vendor"


def build_agent(sdk: Any, creds: dict[str, str], plan: Plan) -> tuple[Any, Any]:
    """Return (client, agent). No network. `sdk` is the agora_agent module (mockable)."""
    client = sdk.Agora(
        area=sdk.Area.US,
        app_id=creds["AGORA_APP_ID"],
        app_certificate=creds["AGORA_APP_CERTIFICATE"],
    )
    if plan.llm == "openrouter":
        llm = sdk.OpenAI(
            api_key=creds["OPENROUTER_API_KEY"],
            base_url=OPENROUTER_CHAT_URL,
            model=plan.llm_model,
            system_messages=[{"role": "system", "content": "You are a brief test assistant."}],
            greeting_message="Hello, this is a contract capture test.",
        )
    else:  # Agora-managed model, no key
        llm = sdk.OpenAI(
            model="gpt-4o-mini",
            system_messages=[{"role": "system", "content": "You are a brief test assistant."}],
            greeting_message="Hello, this is a contract capture test.",
        )
    agent = (
        sdk.Agent(client=client, turn_detection={"language": "en-US"})
        .with_stt(sdk.DeepgramSTT(model="nova-3", language="en"))
        .with_llm(llm)
        .with_tts(sdk.MiniMaxTTS(model="speech_2_6_turbo", voice_id="English_captivating_female1", sample_rate=24000))
    )
    if not os.environ.get("OJIN_CONTROL_NO_AVATAR"):  # control run: same agent, plain audio, no avatar vendor
        agent = agent.with_avatar(
            sdk.GenericAvatar(
                api_key=plan.avatar_key,
                api_base_url=plan.api_base_url,
                avatar_id=plan.avatar_id,
                agora_uid=plan.avatar_uid,
                # GenericAvatar has no idle field; additional_params is merged into params.
                **(
                    {"additional_params": {"activity_idle_timeout": plan.avatar_idle_timeout}}
                    if plan.avatar_idle_timeout
                    else {}
                ),
            )
        )
    return client, agent


def masked_config(plan: Plan, creds: dict[str, str]) -> dict[str, Any]:
    """The agent config as it would be sent, every secret cut to 4 characters."""
    llm: dict[str, Any] = {"vendor": "openai", "model": plan.llm_model if plan.llm == "openrouter" else "gpt-4o-mini"}
    if plan.llm == "openrouter":
        llm.update(url=OPENROUTER_CHAT_URL, api_key=mask(creds.get("OPENROUTER_API_KEY", "")) or "<MISSING>")
    else:
        llm["credentials"] = "Agora-managed (no key)"
    cfg = {
        "app_id": mask(creds.get("AGORA_APP_ID", "")) or "<MISSING>",
        "app_certificate": mask(creds.get("AGORA_APP_CERTIFICATE", "")) or "<MISSING>",
        "channel": plan.channel,
        "agent_uid": plan.agent_uid,
        "remote_uids": plan.remote_uids,
        "idle_timeout_s": plan.idle_timeout,
        "token_expires_in_s": plan.expires_in,
        "asr": {"vendor": "deepgram", "model": "nova-3", "credentials": "Agora-managed (no key)"},
        "llm": llm,
        "tts": {"vendor": "minimax", "model": "speech_2_6_turbo", "credentials": "Agora-managed (no key)"},
        "avatar": {
            "vendor": "generic",
            "api_key": mask(plan.avatar_key),
            "api_base_url": plan.api_base_url,
            "avatar_id": plan.avatar_id,
            "agora_uid": plan.avatar_uid,
        },
    }
    return cfg  # every secret above is already cut to 4 characters


def parse_tunnel_url(text: str) -> str | None:
    m = TUNNEL_RE.search(text)
    return m.group(0) if m else None


def start_tunnel(popen: Callable[..., Any] = subprocess.Popen, timeout: float = 30.0) -> tuple[Any, str]:
    proc = popen(
        ["cloudflared", "tunnel", "--url", f"http://localhost:{STUB_PORT}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    result: list[str] = []

    def reader() -> None:
        for line in proc.stderr:
            url = parse_tunnel_url(line)
            if url and not result:
                result.append(url)

    threading.Thread(target=reader, daemon=True).start()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not result:
        if proc.poll() is not None:
            break
        time.sleep(0.1)
    if not result:
        stop_proc(proc)
        raise RuntimeError("cloudflared did not report a trycloudflare URL")
    return proc, result[0]


def stop_proc(proc: Any) -> None:
    try:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
    except Exception as e:  # cleanup must never raise
        print(f"cleanup: tunnel stop problem: {type(e).__name__}", file=sys.stderr)


class StubServer:
    def __init__(self, log_path: Path, port: int = STUB_PORT, start_reply: Any = None):
        import uvicorn

        app = create_capture_app(log_path, {}, start_reply=start_reply)
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self) -> None:
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        if not self.server.started:
            raise RuntimeError("capture stub did not start")

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5)


def read_new_records(log_path: Path, offset: int) -> tuple[list[dict[str, Any]], int]:
    if not log_path.exists():
        return [], offset
    with log_path.open("rb") as f:
        f.seek(offset)
        data = f.read()
    records = [json.loads(line) for line in data.decode("utf-8").splitlines() if line.strip()]
    return records, offset + len(data)


def format_record(rec: dict[str, Any]) -> str:
    body = rec.get("body_json")
    keys = sorted(body.keys()) if isinstance(body, dict) else None
    shown = (
        json.dumps(redact_json(body), indent=1)[:MAX_PRINT_BODY] if body is not None else (rec.get("body_text") or "")
    )
    return (
        f"+{rec.get('t_rel_s')}s {rec['method']} {rec['path']}  query={rec.get('query')}\n"
        f"headers={json.dumps(rec.get('headers'))}\n"
        f"body_keys={keys} bytes={rec.get('body_bytes')}\n"
        f"body={shown[:MAX_PRINT_BODY]}\n"
        f"answered={json.dumps(rec.get('answered'))}"
    )


def print_plan(plan: Plan, creds: dict[str, str], need: list[str]) -> None:
    missing = [n for n in need if n not in creds]
    print("DRY RUN: nothing is started or called.\n")
    print("Agent config that would be sent (secrets cut to 4 chars):")
    print(json.dumps(masked_config(plan, creds), indent=2))
    print(f"\nCapture stub:  http://127.0.0.1:{STUB_PORT}  (logs to capture.jsonl); Agora URL {plan.api_base_url}")
    print(f"Tunnel:        cloudflared tunnel --url http://localhost:{STUB_PORT}")
    print("\nSteps (--live):")
    for i, s in enumerate(
        [
            f"require {APPROVAL_VAR}=yes and --tunnel-url or --start-tunnel",
            "start the capture stub; with --start-tunnel start cloudflared and parse the trycloudflare URL",
            "build the agent (Deepgram nova-3 STT, LLM, MiniMax TTS, GenericAvatar) and start ONE session",
            "wait up to 60 s for the stub to log a request",
            "ALWAYS in finally: stop the agent (REST leave), stop the tunnel, stop the stub",
            "print captured requests (headers/body masked) and keep them in capture.jsonl",
        ],
        1,
    ):
        print(f"  {i}. {s}")
    print(f"\nSafety bounds: idle_timeout={plan.idle_timeout}s, token expires_in={plan.expires_in}s, one agent.")
    print(f"Env names needed: {', '.join(need)}; missing now: {', '.join(missing) or 'none'}")


def _stop_session(session: Any, out: Callable[[str], None]) -> bool:
    try:
        if getattr(session, "id", None):
            session.stop()
            out("agent stopped")
            return True
    except Exception as e:
        print(f"cleanup: agent stop problem: {type(e).__name__}", file=sys.stderr)
    return False


def run_live(
    args: argparse.Namespace,
    plan: Plan,
    creds: dict[str, str],
    sdk: Any,
    *,
    environ: dict[str, str] | None = None,
    popen: Callable[..., Any] = subprocess.Popen,
    stub_factory: Callable[[Path], Any] | None = None,
    wait_s: float = 60.0,
    timings: tuple[float, float, float] | None = None,
    idle_total_s: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
    out: Callable[[str], None] = print,
) -> list[dict[str, Any]]:
    environ = os.environ if environ is None else environ
    scenario = getattr(args, "scenario", "start")
    if scenario not in SCENARIOS:
        raise Refused(f"unknown scenario {scenario!r}")
    if scenario == "idle":
        plan.avatar_idle_timeout = plan.avatar_idle_timeout or IDLE_AVATAR_TIMEOUT_S
    if stub_factory is None:
        stub_factory = (lambda path: StubServer(path, start_reply=START_REPLY)) if scenario != "start" else StubServer
    wait_start, run_after, tail = timings or STOP_TIMINGS
    idle_total = IDLE_TOTAL_S if idle_total_s is None else idle_total_s
    if environ.get(APPROVAL_VAR) != "yes":
        raise Refused(f"refusing --live: {APPROVAL_VAR}=yes is not set in the environment")
    if not (args.tunnel_url or args.start_tunnel):
        raise Refused("refusing --live: give --tunnel-url https://... or --start-tunnel")
    if args.tunnel_url and not args.tunnel_url.startswith("https://"):
        raise Refused("--tunnel-url must be https://")

    log_path = Path(args.log)
    offset = log_path.stat().st_size if log_path.exists() else 0
    stub = tunnel = session = None
    captured: list[dict[str, Any]] = []
    try:
        stub = stub_factory(log_path)
        stub.start()
        if args.start_tunnel:
            tunnel, plan.tunnel_url = start_tunnel(popen)
            out(f"tunnel up: {plan.tunnel_url}")
        else:
            plan.tunnel_url = args.tunnel_url
        _client, agent = build_agent(sdk, creds, plan)
        session = agent.create_session(
            channel=plan.channel,
            agent_uid=plan.agent_uid,
            remote_uids=plan.remote_uids,
            name=f"ojin-capture-{int(time.time())}",
            idle_timeout=plan.idle_timeout,
            expires_in=plan.expires_in,
        )
        agent_id = session.start()
        out(f"agent started: {agent_id}")
        if scenario == "start":
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline and not captured:
                new, offset = read_new_records(log_path, offset)
                captured.extend(new)
                if not captured:
                    sleep(0.5)
            sleep(min(2.0, wait_s))  # short grace to collect follow-up requests
        elif scenario == "stop":
            deadline = time.monotonic() + wait_start
            while time.monotonic() < deadline and not captured:
                new, offset = read_new_records(log_path, offset)
                captured.extend(new)
                if not captured:
                    sleep(0.5)
            if not captured:
                out("no /session/start seen; stopping the agent anyway")
            captured_until = time.monotonic() + run_after
            while time.monotonic() < captured_until:
                new, offset = read_new_records(log_path, offset)
                captured.extend(new)
                sleep(0.5)
            out("stopping the agent now (stub and tunnel stay up)")
            stopped = _stop_session(session, out)
            session = None if stopped else session
            stop_deadline = time.monotonic() + tail
            while time.monotonic() < stop_deadline:
                new, offset = read_new_records(log_path, offset)
                captured.extend(new)
                sleep(0.5)
        else:  # idle: nobody joins; log everything until the avatar idle timeout fires
            deadline = time.monotonic() + idle_total
            while time.monotonic() < deadline:
                new, offset = read_new_records(log_path, offset)
                captured.extend(new)
                sleep(0.5)
        new, offset = read_new_records(log_path, offset)
        captured.extend(new)
    finally:
        if session is not None:
            _stop_session(session, out)
        if tunnel is not None:
            stop_proc(tunnel)
        if stub is not None:
            try:
                stub.stop()
            except Exception as e:
                print(f"cleanup: stub stop problem: {type(e).__name__}", file=sys.stderr)
    out(f"captured {len(captured)} request(s); also in {log_path}")
    for rec in captured:
        out("-" * 60)
        out(format_record(rec))
    if not captured:
        out("no request seen within the wait window")
    return captured


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="print the plan only (default)")
    mode.add_argument("--live", action="store_true", help=f"run for real; needs {APPROVAL_VAR}=yes")
    p.add_argument("--tunnel-url", help="existing https tunnel URL pointing at the stub")
    p.add_argument("--start-tunnel", action="store_true", help="start cloudflared as a subprocess")
    p.add_argument("--scenario", choices=SCENARIOS, default="start", help="start (default), stop or idle")
    p.add_argument("--llm", choices=sorted(LLM_ENV), default="openrouter")
    p.add_argument("--log", default="capture.jsonl")
    args = p.parse_args(argv)

    plan = Plan(channel=f"ojin-capture-{int(time.time())}", llm=args.llm)
    need = REQUIRED_ENV + LLM_ENV[args.llm]
    creds = load_secrets(need)
    if not args.live:
        print_plan(plan, creds, need)
        if all(n in creds for n in need):
            import agora_agent as sdk

            try:
                build_agent(sdk, creds, plan)  # offline: pydantic validation only, no network
                print("SDK offline validation of the vendor config: ok")
            except Exception as e:
                print(f"SDK offline validation FAILED: {type(e).__name__}: {str(e)[:200]}")
        return 0
    try:
        if os.environ.get(APPROVAL_VAR) != "yes":
            raise Refused(f"refusing --live: {APPROVAL_VAR}=yes is not set in the environment")
        missing = [n for n in need if n not in creds]
        if missing:
            raise Refused(f"missing credentials (names): {', '.join(missing)}")
        import agora_agent as sdk

        run_live(args, plan, creds, sdk)
    except Refused as e:
        print(str(e), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
