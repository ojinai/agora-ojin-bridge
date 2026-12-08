# Browser demo (no-vendor route)

Talk to the Ojin avatar in a browser. A tiny local server starts an Agora ConvoAI agent without an avatar (uid 1) and
the bridge worker (uid 2, Docker). The page joins as uid 100, publishes your microphone and plays uid 2 only. Route
background: [`no-vendor-route.md`](no-vendor-route.md).

## Run it

Prerequisites: Docker running, image `ojin-agora-worker:amd64` built (the repo's `src/` is mounted over `/app/src`, so no
rebuild is needed after code edits), and `AGORA_APP_ID`, `AGORA_APP_CERTIFICATE`, `OJIN_API_KEY`, `OJIN_FACE_CONFIG_ID` in `.env`
(copy of `.env.example`; or the file named by `AGORA_ENV_SECRETS_FILE`, or the process environment). They are read by
name inside the server process only. Optional `OJIN_WS_URL` changes the Ojin
realtime endpoint (default `wss://models.ojin.ai/realtime`). `./scripts/run_demo.sh` does the build check and the run in one go.

```
./scripts/run_demo.sh
# or by hand: AGORA_CAPTURE_APPROVED=yes uv run python scripts/demo_server.py --live
```

Open <http://127.0.0.1:8765>, click Start, allow the microphone, wait for the avatar (the first start takes up to about
45 s: "waking up" is shown until the first video frame of uid 2 arrives), then talk. The agent greets you first. Stop
ends the session; so does closing the tab, Ctrl+C on the server, or the 10-minute session limit. Worker log:
`evidence/demo/worker-<time>.log`. Without `--live` and the approval variable the script only prints what it would do.

Offline checks (no Docker, no network): `uv run pytest -q` and `uv run python scripts/check_demo.py`.

## What the server does

- `POST /api/session`: mints an RTC token for uid 100 (publisher, 600 s), starts the worker and the agent through
  `SessionManager`, returns `{session_id, app_id, channel, uid, token, expires_in_s, uids}`. A second call while a
  session runs gets 409. A start error gets a generic 502 (the message stays in the server log).
- `POST /api/session/{id}/stop`, `GET /api/health`.
- Binds `127.0.0.1` only (fixed in the script) and rejects requests whose Host header is not localhost.
- Secrets: the App Certificate, the Ojin key and the worker token never appear in any response. The browser receives the
  App ID (not secret) and its own 10-minute token.
- If the worker exits by itself, the next health or start call cleans the session up. On exit everything is stopped.

## Client rule in the page

uid 1 (the agent) is never subscribed and never rendered; only uid 2's video and audio are played. The page lists the
uid map and a debug panel (uids present, first-frame flag, video fps).

## Agora Web SDK choice

`agora-rtc-sdk-ng` 4.24.9 (published 13 Oct 2026, older than two weeks), vendored at
`demo/vendor/AgoraRTC_N-4.24.9.js` (from jsDelivr, `npm/agora-rtc-sdk-ng@4.24.9/AgoraRTC_N-production.js`, sha256
`63a04a823e6e589a6dd4384e2c175a8e6f70c313f6f58aa88fd92e436ced55fe`). Vendored so the demo has no CDN dependency and the
version cannot drift. Check Agora's licence terms before redistributing the file outside this repo.

## Cost

One session uses: Agora ConvoAI agent minutes (agent, STT, TTS, managed LLM), Agora RTC minutes for uid 2 and uid 100,
and one Ojin session (Ojin credits). Free-tier allowances are UNVERIFIED: check Agora's pricing page and
usage dashboard first. One session at a time, at most 10 minutes (token and worker limit), agent idle timeout 60 s.

## Limits

- Barge-in: when you speak over the avatar the worker cancels the Ojin utterance and the avatar goes back to its idle
  face (details and knobs in `no-vendor-route.md`). Unit-tested with fakes only; not yet checked live. Check the worker
  log for `barge_in reason=...` lines and `interruptions` in the SUMMARY. Disable with `WORKER_BARGE_IN=0`.
- First wake takes up to about 45 s (Ojin cold start); the agent's greeting is held and played once ready.
- The worker runs as an emulated x86 container (`linux/amd64`) on Apple silicon, so frame rate and latency are worse
  than native; about 22 to 24 fps was seen in the live test.
- Audio comes from the agent's speech only (no text path). Local, single-user: not a deployment.
- The browser side (SDK calls, first-frame event, mic permission) is only verified against fakes until a live run.

## First live result, 27 Nov 2026
Run in Chrome on a Mac against an Ojin face: the avatar appeared about 10 s after Start (the first run was slower, it was waking), the page played only uid 2, and a person talked to it through the microphone. Lip sync judged "very nearly perfect" by eye with the 140 ms audio delay; accepted for now, to improve later. A layout bug that hid the video box (zero width) was fixed. Not yet checked: barge-in (interrupting the avatar), long sessions, other browsers, and the cost per minute.
