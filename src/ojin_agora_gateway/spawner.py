"""Spawn one Docker worker per session. Secrets go through a temp env-file that is deleted right after the
container has started (never on a command line, never in an image layer)."""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

IMAGE = os.environ.get("OJIN_WORKER_IMAGE", "ojin-agora-worker")
PLATFORM = os.environ.get("OJIN_WORKER_PLATFORM", "linux/arm64")


def build_env(values: dict[str, str]) -> str:
    for k, v in values.items():
        if "\n" in v or "\r" in v or "=" in k:
            raise ValueError(f"unsafe env entry {k!r}")
    return "".join(f"{k}={v}\n" for k, v in values.items())


def docker_run(
    env: dict[str, str],
    *,
    name: str,
    image: str = IMAGE,
    mounts: tuple[tuple[str, str], ...] = (),
    cmd: tuple[str, ...] = ("python", "-m", "ojin_agora_gateway.worker"),
    platform: str = PLATFORM,
    popen: Callable[..., Any] = subprocess.Popen,
    stdout: Any = None,
    env_read_wait_s: float = 1.5,
) -> Any:
    """Start the worker container; returns the Popen of `docker run`. The env-file is deleted afterwards."""
    fd, path = tempfile.mkstemp(prefix="worker-env-", suffix=".env")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(build_env(env))
        os.chmod(path, 0o600)
        args = ["docker", "run", "--rm", "--name", name, "--platform", platform, "--env-file", path]
        for host, ctr in mounts:
            args += ["-v", f"{host}:{ctr}"]
        proc = popen([*args, image, *cmd], stdout=stdout, stderr=subprocess.STDOUT if stdout else None)
        time.sleep(env_read_wait_s)  # docker reads --env-file at start-up
        return proc
    finally:
        Path(path).unlink(missing_ok=True)


class DockerSessionStarter:
    """VENDOR ROUTE (dead, kept for its test; the live path is adapters.DockerWorkerSpawner).

    `SessionStarter` that runs one worker container per session. The worker exits by itself on its idle timeout or
    when the channel is empty; `stop` force-removes the container (Agora sends no stop call)."""

    def __init__(
        self,
        *,
        popen: Callable[..., Any] = subprocess.Popen,
        run: Callable[..., Any] = subprocess.run,
        image: str = IMAGE,
        env_read_wait_s: float = 1.5,
    ):
        self._popen, self._run, self._image, self._wait = popen, run, image, env_read_wait_s
        self.procs: dict[str, Any] = {}

    @staticmethod
    def container_name(session_id: str) -> str:
        return "ojin-agora-worker-" + "".join(c for c in session_id if c.isalnum() or c in "-_")[:40]

    async def start(self, ctx: Any) -> None:
        env = {
            "AGORA_APP_ID": ctx.app_id,
            "AGORA_TOKEN": ctx.token,
            "AGORA_CHANNEL": ctx.channel,
            "AGORA_UID": ctx.uid,
            "OJIN_FACE_CONFIG_ID": ctx.ojin_face_config_id,
            "OJIN_API_KEY": ctx.api_key,
            "VIDEO_ENCODING": ctx.video_encoding,
        }
        self.procs[ctx.session_id] = docker_run(
            env,
            name=self.container_name(ctx.session_id),
            image=self._image,
            popen=self._popen,
            env_read_wait_s=self._wait,
        )

    async def stop(self, session_id: str) -> None:
        self.procs.pop(session_id, None)
        self._run(["docker", "rm", "-f", self.container_name(session_id)], capture_output=True, check=False)
