"""Real adapters for `manager.py` (Agora agent SDK, RTC token, Docker). No network at import time."""

from __future__ import annotations

import os
import subprocess
import time
from typing import Any

from .manager import SessionConfig
from .spawner import IMAGE, docker_run

OPENROUTER_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"


def build_no_avatar_agent(sdk: Any, creds: dict[str, str], cfg: SessionConfig, *, llm: str = "managed",
                          llm_model: str = "openai/gpt-4o-mini") -> tuple[Any, Any]:  # fmt: skip
    """Same pipeline as scripts/capture_run.build_agent (Deepgram STT, MiniMax TTS 24 kHz) but NO `.with_avatar`."""
    client = sdk.Agora(area=sdk.Area.US, app_id=creds["AGORA_APP_ID"], app_certificate=creds["AGORA_APP_CERTIFICATE"])
    kw: dict[str, Any] = {"system_messages": [{"role": "system", "content": cfg.system_prompt}]}
    if cfg.greeting:
        kw["greeting_message"] = cfg.greeting
    if llm == "openrouter":
        llm_obj = sdk.OpenAI(api_key=creds["OPENROUTER_API_KEY"], base_url=OPENROUTER_CHAT_URL, model=llm_model, **kw)
    else:  # Agora-managed model, no key
        llm_obj = sdk.OpenAI(model="gpt-4o-mini", **kw)
    agent = (
        sdk.Agent(client=client, turn_detection=_turn_detection())
        .with_stt(sdk.DeepgramSTT(model="nova-3", language="en"))
        .with_llm(llm_obj)
        .with_tts(sdk.MiniMaxTTS(model="speech_2_6_turbo", voice_id="English_captivating_female1", sample_rate=24000))
    )
    # Speaker lock (SAL) is OFF by default. In "locking" mode the agent latches onto the first clear voice on the user's
    # track; in this demo the first voice the user's microphone hears can be the avatar's own greeting from the
    # speakers, so the lock can shut the real user out. 7 Dec 2026: with the lock on, a person's first two questions got
    # no reply (probable cause, not proven). AGORA_SAL=locking or =recognition turns it on.
    sal = os.environ.get("AGORA_SAL", "off")
    if sal in ("locking", "recognition") and hasattr(agent, "with_sal"):
        agent = agent.with_sal(sdk.SalConfig(sal_mode=sal))
    return client, agent


def _turn_detection() -> dict[str, Any]:
    """The agent stops talking when the user's voice lasts `interrupt_duration_ms`; a cough is shorter than 500 ms, so
    the default is 500 (AGORA_INTERRUPT_MS overrides it). Chris's live test on 27 Nov: a cough stopped the avatar
    with the engine default."""
    return {"language": "en-US", "interrupt_duration_ms": float(os.environ.get("AGORA_INTERRUPT_MS", "500"))}


class AgoraAgentHandle:
    def __init__(self, session: Any, agent_id: str):
        self._session, self.agent_id, self._stopped = session, agent_id, False

    def say(self, text: str) -> None:
        self._session.say(text)

    def history(self) -> list[dict[str, Any]]:
        """What the agent heard and said so far (Agora's history API; only while the agent runs). Each entry has
        `role` ("user" or "assistant"), `content` and `speech_start_ms` (epoch ms, may be missing)."""
        resp = self._session.get_history()
        contents = getattr(resp, "contents", None)
        if contents is None and isinstance(resp, dict):
            contents = resp.get("contents")
        out = []
        for c in contents or []:
            get = c.get if isinstance(c, dict) else (lambda k, _c=c: getattr(_c, k, None))
            out.append({"role": get("role"), "content": get("content"), "speech_start_ms": get("speech_start_ms")})
        return out

    def stop(self) -> None:
        if not self._stopped:  # idempotent: scripts may stop the agent early to let the worker drain
            self._stopped = True
            self._session.stop()


class AgoraAgentLauncher:
    def __init__(self, sdk: Any, creds: dict[str, str], *, llm: str = "managed", llm_model: str = "openai/gpt-4o-mini"):
        self.sdk, self.creds, self.llm, self.llm_model = sdk, creds, llm, llm_model

    def start(self, cfg: SessionConfig, name: str) -> AgoraAgentHandle:
        _client, agent = build_no_avatar_agent(self.sdk, self.creds, cfg, llm=self.llm, llm_model=self.llm_model)
        session = agent.create_session(
            channel=cfg.channel,
            agent_uid=cfg.agent_uid,
            remote_uids=list(cfg.remote_uids),
            name=f"{name}-{int(time.time())}",
            idle_timeout=cfg.idle_timeout_s,
            expires_in=cfg.token_ttl_s,
        )
        return AgoraAgentHandle(session, session.start())


class RtcTokenMinter:
    def __init__(self, app_id: str, app_certificate: str, generate: Any = None):
        if generate is None:
            from agora_agent.agentkit import generate_rtc_token as generate
        self._app_id, self._cert, self._gen = app_id, app_certificate, generate

    def mint(self, channel: str, uid: str, ttl_s: int) -> str:
        return self._gen(self._app_id, self._cert, channel, int(uid), 1, ttl_s)  # role 1 = publisher


class DockerWorkerSpawner:
    """One container per session. `mounts` can overlay src (`/app/src`) to run edited code without an image rebuild."""

    def __init__(self, *, image: str = IMAGE, platform: str = "linux/amd64", mounts: tuple[tuple[str, str], ...] = (),
                 stdout_for: Any = None, popen: Any = subprocess.Popen, run: Any = subprocess.run,
                 env_read_wait_s: float = 1.5):  # fmt: skip
        self.image, self.platform, self.mounts, self.stdout_for = image, platform, mounts, stdout_for
        self._popen, self._run, self._wait = popen, run, env_read_wait_s

    def spawn(self, env: dict[str, str], name: str) -> Any:
        return docker_run(
            env,
            name=name,
            image=self.image,
            mounts=self.mounts,
            cmd=("python", "-m", "ojin_agora_gateway.worker"),
            platform=self.platform,
            popen=self._popen,
            stdout=self.stdout_for(name) if self.stdout_for else None,
            env_read_wait_s=self._wait,
        )

    def stop(self, name: str) -> None:
        self._run(["docker", "rm", "-f", name], capture_output=True, check=False)
