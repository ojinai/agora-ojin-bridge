# No-vendor route: Ojin avatar next to an Agora ConvoAI agent

Status: proven live on 27 Nov 2026 (worker uid 2 published; see "Live result" below and the README's Known limits for
what is and is not measured). Long-run behaviour is NOT measured; `scripts/live_m3.py` produces the evidence.
Running it by hand without the demo server: see the `docker run` example in `docs/agora/ojin.mdx`; the worker stops after
`WORKER_MAX_SECONDS` (default 25), so raise it for a conversation.

## What it is

The generic avatar vendor route is dead: the Agora engine never delivers the agent's TTS audio to the vendor endpoint
(see `docs/observed-contract.md`). So the avatar is not an Agora vendor at all:

1. The Agora ConvoAI agent runs WITHOUT an avatar (uid 1). It speaks into the channel as usual.
2. Our bridge worker (one Docker container per session, `WORKER_MODE=bridge`) joins the same channel as uid 2, hears
   uid 1's audio, sends it to an Ojin STV session, and publishes the Ojin video and audio back into the channel as uid 2.
3. Clients play uid 2.

Code: `manager.py` (create/stop, ports), `adapters.py` (Agora SDK agent, RTC token, Docker), `bridge_worker.py`,
`bridge.py`, `media.py` (worker), `viewer.py` and `av_record.py` (test viewer). Session lifecycle:
`SessionManager.create(SessionConfig)` mints the uid-2 token, spawns the worker, then starts the agent; `stop(id)` stops
the agent and removes the container, attempting both even if one fails; a failed agent start rolls the worker back.

## Client rule

Play uid 2 only (it carries both the avatar video and the matching, Ojin-paced audio). Mute or ignore uid 1: it carries
the same speech earlier and unsynchronised, so playing both gives an echo and breaks lip-sync. Do not auto-play every
remote user.

## uid map

| uid | Who | Publishes | Notes |
| --- | --- | --- | --- |
| 1 | Agora ConvoAI agent (`agent_uid`) | audio | Client must ignore it. Worker listens to it (`WORKER_AGENT_UID`). |
| 2 | Bridge worker (`worker_uid`) | video + audio | The avatar. Must differ from the agent uid and every remote uid. |
| 100 | End user / test viewer | audio (real user) | In `remote_uids`, so the agent listens to it. The test viewer is audience-only. |

## Token needs

- Worker (uid 2): an RTC token for that exact channel and uid with PUBLISHER role (the manager mints it, default TTL
  600 s via App ID + App Certificate). Needs publish rights because it publishes video and audio.
- Client (uid 100 or any user): its own token for the same channel; audience role is enough to watch.
- Agent: handled by the agora-agents SDK (`create_session`), which uses App ID + App Certificate.
- Ojin: an API key passed to the worker through a temp env-file, never argv or logs. The
  worker connects to `OJIN_WS_URL` (default: the Ojin realtime endpoint) with `OJIN_FACE_CONFIG_ID` (required); the demo scripts read both from the
  environment.

## Limits and known gaps

- Barge-in is detected in the worker and forwarded to Ojin (see "Barge-in" below). Written and unit-tested against
  fakes only: the live behaviour of the Ojin cancel and the real timing are NOT yet verified.
- Audio comes only from the agent's channel audio; there is no text or transcript path to Ojin.
- One worker process per session (the Agora server SDK allows one instance per process); Linux only, so macOS dev goes
  through Docker `linux/amd64`. `SessionManager` defaults to one session at a time.
- Cold start and lazy session: the Ojin session is NOT opened when the worker starts (an idle session goes stale
  if no audio arrives within roughly 30-45 s, and then no frames come back and no error is logged). The worker opens
  it on the first of: a non-agent, non-self user joining the channel, or the first loud agent audio frame. Opening
  takes about 20 s; agent audio in the meantime is held (at most 45 s, oldest dropped, counted as
  `held_audio_dropped_s` in the SUMMARY) and fed once ready, so a greeting is delayed, not lost. (The cap was 20 s until 7 Dec 2026: a live run with a cold 30 s start dropped the whole greeting, so it is now 45 s, the longest start seen. Not re-checked live on a cold start.)
- Failure is loud: if the session is not ready 45 s after opening, or no video frame follows audio for 10 s, the worker
  logs `ojin session not ready after N s` / `ojin session stale: ...`, closes the session and puts the text in the
  SUMMARY as `ojin_error` (`ojin_opens` and `ojin_stale` count reopens). A session that ends mid-call, goes stale or has
  been idle for 25 s is closed and reopened on the next agent turn. If the first open fails the worker gives up.
- Log markers: `BRIDGE_LISTENING` = worker joined, no Ojin session yet. `BRIDGE_READY` = an Ojin session became ready
  (informational: it only appears after a user joined or the agent spoke, and may appear once per run). Scripts must
  not wait for `BRIDGE_READY` before the agent speaks; `live_m3.py` waits only to keep its recording tidy.
- Worker env knobs: `WORKER_VIDEO_DOWNSCALE` (integer decimation, default 2 = 400x720; 1 = full 800x1440) and
  `WORKER_AUDIO_DELAY_MS` (default 140: of clips rendered at 0, 140 and 280 ms, 140 sounded closest by ear on 27 Nov; positive delays the published audio relative to the video, negative is ignored).
  `live_m3.py` passes them from `M3_DOWNSCALE` and `M3_AUDIO_DELAY_MS`.
- Video is Ojin's 800x1440 portrait RGB, decimated 2x in the worker and published as I420 at 25 fps.
- Frame rate seen by the viewer was about 22 fps, below the 25 fps published: not yet explained (SDK encode or network).
- Agora's SDK licence terms for a vendor-hosted deployment are unsettled (see README).
- A/V offset from the viewer is an estimate from arrival times, not glass-to-glass latency.

## Barge-in

Why: when the user speaks over the avatar, Agora's engine stops the agent's TTS, but the worker had already sent that
audio to Ojin, which went on rendering it. The worker now cancels the Ojin utterance itself (`WORKER_BARGE_IN`, default
on; code in `barge_in.py` and `BridgePump.interrupt` in `bridge.py`).

Cancel: `OjinSTVClient.interrupt()` (ojin-client 0.12.4, read from source): fades the current turn, sends an
`OjinCancelInteractionMessage` to the server, drops audio still queued toward it and returns True if a cancel was sent
(False when nothing is playing or one is already settling). The server answers with fade-out then idle frames; input
for a new turn that arrives while the cancel settles is deferred by the client and replayed. The Agora SDK exposes no
"agent interrupted" event (`session.on` only knows `started`, `stopped`, `error`), so the worker infers it.

Detection, only while the avatar is busy (turn open, Ojin says it is speaking, or speech is still owed to the viewer):

1. `user_voice+agent_stop` (primary): sustained user voice (energy VAD on every non-agent uid, hysteresis, at least
   350 ms) AND the agent's audio has been quiet for 200 ms. The agent stopping is Agora's own decision that the user
   interrupted, so noise or echo that does not stop the agent never cuts the avatar.
2. `agent_stop`: the agent went quiet while Ojin still owes more than 2 s of speech AND the user made any loud sound
   in the last 1.5 s (a soft interruption below the debounce). A quiet agent without a user sound is a natural end.
3. `user_voice`: only if `WORKER_BARGE_FORCE_MS` > 0 (default 0 = off): user voice that long even if the agent still
   talks.

On interrupt: queued, held and half-sent agent audio is dropped, the sink's delayed-audio queue is cleared, Ojin's
frames stamped before the cancel are dropped without publishing (the consumer compares `frame.pts` with the monotonic
time of the cancel), the rest of that agent utterance is dropped until the agent has been quiet 200 ms, and turn
state resets. Ojin's idle face keeps being published. One log line, no text:
`barge_in reason=... dropped_audio_ms=... dropped_frames=... cancel=sent|noop|none|error`. If the cancel raises, the
Ojin session is closed and reopened on the next turn (about 20 s cold start) so no stale speech can play. The SUMMARY
has `interruptions`, `barge_dropped_audio_ms`, `barge_dropped_frames`, `barge_cancel_errors`.

Knobs (worker env, passed through `worker_env`): `WORKER_BARGE_IN` (1), `WORKER_BARGE_VAD_ON_RMS` (500),
`WORKER_BARGE_VAD_OFF_RMS` (250), `WORKER_BARGE_MIN_USER_MS` (350), `WORKER_BARGE_HANG_MS` (200),
`WORKER_BARGE_AGENT_QUIET_MS` (200), `WORKER_BARGE_AGENT_STOP_OUTSTANDING_MS` (2000), `WORKER_BARGE_USER_RECENT_MS`
(1500), `WORKER_BARGE_FORCE_MS` (0). RMS is on 16-bit samples (full scale 32768).

Known risks: the thresholds are guesses until tuned on real microphone levels; echo of the avatar into the user's mic
only matters if it also makes the agent stop; the user's audio is only measured (energy), never stored.

## Cost and free tier (UNVERIFIED, check before relying)

Per live session you consume: Agora ConvoAI agent minutes (agent plus STT, TTS and LLM, all Agora-managed in the test
setup), Agora RTC minutes for worker uid 2 and each viewer, and an Ojin session. I have not
checked current Agora pricing or free-tier allowances; read their pricing page and the project's usage dashboard first.
Test runs are kept short (agent idle timeout 60 s, token TTL 600 s, worker max 150 s, viewer 40 s).

## Checking lip-sync by eye

`viewer.py` writes, under its out dir, `viewer_uid2.mp4` (uid 2 video plus uid 2 audio on a shared wall clock),
`viewer_av_timestamps.json` (every video frame's arrival time and grid slot, every audio chunk's arrival time and
loudness), and the estimate in `viewer_summary.json` under `av`: `offset_ms` (positive: video late), `correlation`,
`audio_first_speech_t`, `video_first_motion_t`. Disable with `VIEWER_RECORD_UID=`. ffmpeg is already in the image.
Live run: `AGORA_CAPTURE_APPROVED=yes uv run python scripts/live_m3.py --live`, output in `evidence/m3/`.

## Live result, 27 Nov 2026 (scripts/live_m3.py)
Second run: viewer got 465 video frames at 24.2 fps (400x720), 20.4 s of avatar audio on uid 2, worker published 657 frames with zero push errors. Estimated A/V offset 160 ms with video late (correlation 0.28, low: treat as rough; check the MP4 by eye).
First run, which failed (runs 1 and 4 failed the same way): the Ojin session was opened when the worker started and the agent spoke about 45 s later, so no frames came back (no error was logged). Fixed by the lazy session and stale detection described under Limits (not yet re-verified live).
