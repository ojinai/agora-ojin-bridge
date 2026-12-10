"""Session manager for the no-vendor route.

create() starts the Agora ConvoAI agent WITHOUT an avatar and spawns one bridge worker (uid 2 by default)
that listens to the agent's audio, sends it to Ojin and publishes the Ojin video and audio into the channel.
stop() tears both down.
Everything external is behind a small port so the manager is unit-tested with fakes; real adapters are in
`adapters.py`. See docs/no-vendor-route.md.
"""

from __future__ import annotations

import itertools
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from .sessions import Busy

log = logging.getLogger("ojin_agora_gateway")

# Exit code of a bridge worker that gave up because its Ojin session never became ready (wrong key or config id,
# service unreachable, ...). The demo server turns it into a short message for the page; the details stay in the
# worker log.
OJIN_FAILED_EXIT = 3


@dataclass(frozen=True)
class SessionConfig:
    channel: str
    ojin_face_config_id: str
    ojin_api_key: str = field(repr=False)
    agent_uid: str = "1"  # the ConvoAI agent; clients must ignore it
    worker_uid: str = "2"  # the bridge worker: the only uid clients play
    remote_uids: tuple[str, ...] = ("100",)  # users the agent listens to
    idle_timeout_s: int = 60  # Agora agent idle timeout
    token_ttl_s: int = 600
    worker_max_seconds: int = 120
    greeting: str | None = None
    system_prompt: str = "You are a brief assistant."
    worker_env: dict[str, str] = field(default_factory=dict)  # extras, for example WORKER_OUT_DIR


class AgentHandle(Protocol):
    agent_id: str

    def say(self, text: str) -> None: ...
    def stop(self) -> None: ...


class AgentLauncher(Protocol):
    def start(self, cfg: SessionConfig, name: str) -> AgentHandle:
        """Start the agent in cfg.channel with NO avatar."""


class TokenMinter(Protocol):
    def mint(self, channel: str, uid: str, ttl_s: int) -> str: ...


class WorkerSpawner(Protocol):
    def spawn(self, env: dict[str, str], name: str) -> Any:
        """Start the bridge worker; returns a handle with poll() (None while running)."""

    def stop(self, name: str) -> None: ...


@dataclass
class Session:
    session_id: str
    channel: str
    worker_uid: str
    agent_uid: str
    worker_name: str
    worker: Any
    agent: AgentHandle

    def say(self, text: str) -> None:
        self.agent.say(text)

    def worker_alive(self) -> bool:
        return self.worker.poll() is None

    def worker_exit_code(self) -> int | None:
        """The worker's exit code, or None while it is still running."""
        return self.worker.poll()


class SessionManager:
    def __init__(
        self,
        *,
        app_id: str,
        launcher: AgentLauncher,
        minter: TokenMinter,
        spawner: WorkerSpawner,
        max_sessions: int = 1,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        self.app_id, self._launcher, self._minter, self._spawner = app_id, launcher, minter, spawner
        self.max_sessions = max_sessions
        counter = itertools.count(1)
        self._new_id = id_factory or (lambda: f"s{next(counter)}")
        self.sessions: dict[str, Session] = {}

    def create(self, cfg: SessionConfig) -> Session:
        if cfg.agent_uid == cfg.worker_uid or cfg.worker_uid in cfg.remote_uids:
            raise ValueError("worker uid must differ from the agent uid and every remote uid")
        if len(self.sessions) >= self.max_sessions:
            raise Busy
        sid = self._new_id()
        name = f"ojin-agora-worker-{sid}"
        env = {
            **cfg.worker_env,
            "AGORA_APP_ID": self.app_id,
            "AGORA_TOKEN": self._minter.mint(cfg.channel, cfg.worker_uid, cfg.token_ttl_s),
            "AGORA_CHANNEL": cfg.channel,
            "AGORA_UID": cfg.worker_uid,
            "WORKER_MODE": "bridge",
            "WORKER_AGENT_UID": cfg.agent_uid,
            "WORKER_MAX_SECONDS": str(cfg.worker_max_seconds),
            "OJIN_API_KEY": cfg.ojin_api_key,
            "OJIN_FACE_CONFIG_ID": cfg.ojin_face_config_id,
        }
        # Worker first: it joins and connects to Ojin while the agent starts, so less of the greeting is missed.
        worker = self._spawner.spawn(env, name)
        try:
            agent = self._launcher.start(cfg, name)
        except Exception:
            self._safe(self._spawner.stop, name)
            raise
        s = Session(sid, cfg.channel, cfg.worker_uid, cfg.agent_uid, name, worker, agent)
        self.sessions[sid] = s
        log.info("session %s: channel %s, agent %s, worker %s", sid, cfg.channel, agent.agent_id, name)
        return s

    def stop(self, session_id: str) -> list[str]:
        """Tear down agent and worker. Both are always attempted; returns the names of the steps that failed."""
        s = self.sessions.pop(session_id, None)
        if s is None:
            return []
        failed = []
        self._log_history(s)  # before the stop: the history API only answers while the agent runs
        if not self._safe(s.agent.stop):
            failed.append("agent")
        if not self._safe(self._spawner.stop, s.worker_name):
            failed.append("worker")
        return failed

    def stop_all(self) -> None:
        for sid in list(self.sessions):
            self.stop(sid)

    @staticmethod
    def _log_history(s: Session) -> None:
        """One line per thing the agent heard or said, so "the agent did not answer" can be told apart from "the
        agent answered but the avatar did not show it". Never raises."""
        history = getattr(s.agent, "history", None)
        if not callable(history):
            return
        try:
            entries = history()
        except Exception as e:  # noqa: BLE001  diagnostics only
            log.warning("session %s: agent history unavailable: %s", s.session_id, type(e).__name__)
            return
        log.info("session %s: agent history, %d entries", s.session_id, len(entries))
        for e in entries:
            log.info("session %s: agent history %s", s.session_id, format_history_entry(e))

    @staticmethod
    def _safe(fn: Callable[..., Any], *args: Any) -> bool:
        try:
            fn(*args)
            return True
        except Exception as e:  # noqa: BLE001  teardown must continue
            log.warning("teardown step failed: %s", type(e).__name__)
            return False


def format_history_entry(e: dict[str, Any]) -> str:
    """`11:45:33.167 user: "And what is the capital of Italy?"` (UTC; `--:--:--` when the time is missing)."""
    ms = e.get("speech_start_ms")
    if isinstance(ms, (int, float)):
        t = time.strftime("%H:%M:%S", time.gmtime(ms / 1000)) + f".{int(ms) % 1000:03d}"
    else:
        t = "--:--:--"
    return f"{t} {e.get('role')}: {e.get('content')!r}"
