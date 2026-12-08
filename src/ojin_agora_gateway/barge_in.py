"""Barge-in detection for the no-vendor bridge (pure logic, no SDK, no asyncio, injectable clock).

The Agora ConvoAI agent stops its own TTS when the user speaks, but the Ojin side keeps rendering the audio it was
already given. The worker therefore has to notice the interruption itself. Evidence it has:

* the user's audio (any uid that is not the agent; uid 100 in the demo): a cheap energy VAD with hysteresis and a
  hangover, so a cough or a click is shorter than `min_user_ms` and a pause inside a word does not reset the run;
* the agent's audio (uid 1): going quiet means Agora's engine accepted the interruption (or the agent finished);
* what Ojin still owes the viewer (`outstanding_ms`: audio fed minus audio played) and whether the avatar is busy.

Decision (`check`), only while the avatar is busy:

1. `user_voice+agent_stop`: sustained user voice AND the agent has been quiet for `agent_quiet_ms`. Agora's engine is
   the authority on "this was a real interruption", so noise or echo that does not stop the agent never cuts the avatar.
2. `agent_stop`: the agent went quiet while Ojin still owes more than `agent_stop_outstanding_ms` of speech AND the
   user made any loud sound within `user_recent_ms`. Covers a soft-spoken interruption that stayed under the VAD
   debounce. Without a recent user sound this is just a natural end of speech and nothing is cut.
3. `user_voice`: only when `force_ms` > 0 (off by default): user voice sustained that long even though the agent is
   still talking.

Agora's own events (agent interrupted) are not exposed by the agora-agents SDK session (`session.on` only has started,
stopped and error), so there is no rule for them; `BridgePump.interrupt("agora_event")` is the hook if one is added.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class BargeInConfig:
    vad_on_rms: float = 500.0  # a frame this loud counts as voice (s16 RMS)
    vad_off_rms: float = 250.0  # once in a run, a frame above this still counts (hysteresis band)
    min_user_ms: int = 350  # sustained voice needed before it can interrupt (debounce)
    hang_ms: int = 200  # a gap shorter than this does not end a run
    agent_quiet_ms: int = 200  # agent counts as stopped after this long without a loud frame
    agent_stop_outstanding_ms: int = 2000
    user_recent_ms: int = 1500
    force_ms: int = 0  # 0 = never interrupt while the agent is still talking

    @classmethod
    def from_worker(cls, cfg: Any) -> BargeInConfig:
        return cls(
            vad_on_rms=cfg.barge_vad_on_rms,
            vad_off_rms=min(cfg.barge_vad_off_rms, cfg.barge_vad_on_rms),
            min_user_ms=cfg.barge_min_user_ms,
            hang_ms=cfg.barge_hang_ms,
            agent_quiet_ms=cfg.barge_agent_quiet_ms,
            agent_stop_outstanding_ms=cfg.barge_agent_stop_outstanding_ms,
            user_recent_ms=cfg.barge_user_recent_ms,
            force_ms=cfg.barge_force_ms,
        )


class UserVad:
    """Energy VAD driven by frame RMS and frame length (sample-count time, deterministic)."""

    def __init__(self, cfg: BargeInConfig):
        self.cfg = cfg
        self.voiced_ms = 0.0  # voiced time in the current run
        self.gap_ms = 0.0
        self.last_voice_at: float | None = None  # clock time of the last frame above `vad_on_rms`

    def reset(self) -> None:
        self.voiced_ms = self.gap_ms = 0.0
        self.last_voice_at = None

    @property
    def sustained(self) -> bool:
        return self.voiced_ms >= self.cfg.min_user_ms

    def frame(self, rms: float, ms: float, now: float) -> None:
        c = self.cfg
        in_run = self.voiced_ms > 0
        if rms >= c.vad_on_rms or (in_run and rms >= c.vad_off_rms):
            self.voiced_ms += ms
            self.gap_ms = 0.0
            if rms >= c.vad_on_rms:
                self.last_voice_at = now
        elif in_run:
            self.gap_ms += ms
            if self.gap_ms >= c.hang_ms:
                self.voiced_ms = self.gap_ms = 0.0


class BargeInDetector:
    def __init__(self, cfg: BargeInConfig | None = None):
        self.cfg = cfg or BargeInConfig()
        self.vad = UserVad(self.cfg)
        self.last_agent_loud_at: float | None = None

    def user_frame(self, rms: float, ms: float, now: float) -> None:
        self.vad.frame(rms, ms, now)

    def agent_loud(self, now: float) -> None:
        self.last_agent_loud_at = now

    def agent_quiet(self, now: float) -> bool:
        last = self.last_agent_loud_at
        return last is None or now - last >= self.cfg.agent_quiet_ms / 1000

    def reset(self) -> None:
        """After an interruption: the same continuing speech must not interrupt again."""
        self.vad.reset()

    def check(self, now: float, busy: bool, outstanding_ms: float) -> str | None:
        if not busy:
            return None
        c, vad = self.cfg, self.vad
        if vad.sustained and self.agent_quiet(now):
            return "user_voice+agent_stop"
        recent = vad.last_voice_at is not None and now - vad.last_voice_at <= c.user_recent_ms / 1000
        if recent and self.agent_quiet(now) and outstanding_ms >= c.agent_stop_outstanding_ms:
            return "agent_stop"
        if c.force_ms > 0 and vad.voiced_ms >= c.force_ms:
            return "user_voice"
        return None
