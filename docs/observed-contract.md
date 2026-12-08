# Observed Agora generic-avatar contract (live captures, 27 Nov 2026)

Captures use the capture stub behind a cloudflared tunnel, one Agora test agent per run (Agora-managed gpt-4o-mini, Deepgram, MiniMax). Secrets are masked to 4 characters.
Raw records: `capture.jsonl` (git-ignored, has a `scenario` tag).

## Requests seen

| When | Method, path | Auth | Body | We answered | What Agora did next |
|---|---|---|---|---|---|
| start run: +0 s; stop run: +0 s (first request) | `POST /vendor/session/start` | `x-api-key: capt***` (the vendor api_key) | `avatar_id`, `quality` ("high"), `version` ("v1"), `video_encoding` ("H264"), `activity_idle_timeout` (120, Agora's default), `area` ("GLOBAL"), `agora_settings` {`app_id`, `token` (masked), `channel`, `uid` ("2"), `enable_string_uid` (false)}, `agora_agent_id` | run 1: `{}`; stop run: `{"session_id": "sess_capture", "status": "started"}` | Nothing further reached the stub, in either run |

Headers also seen: `user-agent: python-requests/2.33.1`, `content-type` and `accept: application/json`, `accept-encoding: gzip`, Cloudflare headers. No other headers of note.

## Scenario `stop` (agent stopped via the SDK 20 s after start; stub and tunnel up 20 s more)

Only the start request arrived (+0 s). No request on stop, none while running, none after. Agora did not use our `session_id` anywhere.
The agent started and stopped without error from Agora's API.

## Scenario `idle` (avatar `activity_idle_timeout` 10 s via `additional_params`, nobody joins, listen 90 s)

Zero requests, not even `/session/start`. The agent was created and stopped without an API error, but Agora never called the stub in 90 s.
Not retried (one-shot rule). Possible causes, untested: the idle override changed what Agora does (for example it starts the avatar lazily, or rejects the vendor
param silently); the new tunnel hostname was not resolvable yet; or with no one in the channel Agora does not start the avatar. The first run needed none of that, so the
override or the lack of a user is the likely trigger. Next step would be one run with the same setup but no override, to separate the two.

## Now OBSERVED
- Start: verb, path, `x-api-key` header, full body shape, `area: GLOBAL`, `activity_idle_timeout` defaults to 120 when not set.
- Agora calls start within about a second of the agent start (without a user in the channel).
- Stopping the agent via the REST API sends nothing to the vendor.
- Agora made no later call using the returned `session_id`.
- The SDK `GenericAvatar` has no idle field; `additional_params={"activity_idle_timeout": N}` is merged into the agent's avatar params (it is accepted by the API at create time).

## Still UNKNOWN
- What response body Agora needs or reads from start (it accepted `{}` and our JSON; both never produced a follow-up).
- Error handling: how Agora reacts to 4xx/5xx or slow starts, and whether it retries.
- Idle behavior: whether Agora ever calls the vendor when the avatar is idle, and whether the 10 s override is honoured.
- Interrupts.
- How to signal "session ended" from our side (Agora gave no stop call, so likely the avatar leaves the RTC channel; to verify).

## Audio routing (27 Nov 2026, live runs after the first capture)
- Control run (same agent, no avatar configured, listener worker uid 2): the worker received the agent's audio over RTC (first remote audio frame, 16.5 s WAV). So the worker's receive path works.
- Avatar run (generic vendor, our worker as the avatar uid, plus a second participant as uid 100 so the agent greets and speaks): the agent's history shows it spoke (greeting and three `say` sentences, with timings), yet both the avatar worker and uid 100 get 0 audio frames; the agent's audio track stays muted (state 0, reason 5 = remote muted) for the whole run.
- Conclusion: with an avatar vendor, the engine does not publish TTS audio into the channel. Agora's LiveAvatar page says the engine "routes synthesized TTS audio to" the vendor and the agent has "no media". The generic page documents no endpoint, socket or handshake for that routing. Only `POST /vendor/session/start` ever reached our stub, so either the engine waits for something in our start response, or it sends audio on a channel we have not provided.
- Open: what Agora sends or expects after `/session/start` (see questions-for-agora.md).

### More attempts at making the engine route audio (27 Nov 2026, all with 0 frames at the worker)
- Richer `/session/start` reply (`ready`, `ws_url`, `audio_sample_rate`) with a catch-all route and a websocket route on the stub: still only `/session/start` reached the stub, nothing else.
- TTS `sample_rate` 24000 (Agora's LiveAvatar page says avatars consume 24 kHz): no change.
- Public Agora pages (generic, Anam, LemonSlice, LiveAvatar) document the avatar's RTC identity and sample rates only; none documents how TTS audio reaches the vendor. The HeyGen page URL tried returned 404.
- Fallback that needs no undocumented protocol: run the agent with no avatar vendor, join a worker to the channel that subscribes to the agent's audio (proven by the control run), and publish the Ojin video and audio under its own uid; the client plays that uid only.
