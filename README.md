# agora-ojin-bridge

Put an Ojin avatar on an Agora Conversational AI agent: a local server, one Docker container and a browser page with a talking, lip-synced avatar. It is self-hosted: you run it yourself with your own Agora and Ojin keys, each billed to your account. It works with Agora Conversational AI on production Ojin: a full spoken conversation with the avatar has passed end to end. (Python package `ojin-agora-gateway`, image `ojin-agora-worker`.)

## Try it with your coding agent

Paste this into a coding agent (Claude Code, Codex, Cursor, ...) that can run shell commands and drive a browser. It
needs no other context.

<details>
<summary>Show the prompt (copy it with the button)</summary>

```text
Set up and smoke-test https://github.com/ojinai/agora-ojin-bridge on this macOS or Linux machine, then
report. Rules: never request, read, print, echo, log or commit any secret value.
1. git clone https://github.com/ojinai/agora-ojin-bridge && cd agora-ojin-bridge
2. Prerequisites: uv provides Python 3.11+ itself (uv sync fetches it), so only stop, and tell me how to install it,
   if `uv --version`, `docker info`, `git --version` or `command -v lsof` fails. Do not check the system python3.
3. Keys stay out of this conversation. Tell me to run `cp .env.example .env` myself in the clone, fill in
   AGORA_APP_ID, AGORA_APP_CERTIFICATE, OJIN_API_KEY and OJIN_FACE_CONFIG_ID locally (the section "Get your keys" of README.md in the clone, below this prompt,
   says where each one comes from), and say when it is done. Wait for that. Never open, cat or print .env. Then check only that the NAMES are
   set: `for n in AGORA_APP_ID AGORA_APP_CERTIFICATE OJIN_API_KEY OJIN_FACE_CONFIG_ID; do grep -Eq "^(export )?$n=[\"']?[^\"'[:space:]]" .env && echo "$n set" ||
   echo "$n MISSING"; done`. If any is MISSING (a missing or empty value, including "" or ''), tell me which name and wait again.
4. Check port 8765 is free first: `lsof -nP -iTCP:8765 -sTCP:LISTEN` must print nothing; if something is listening, stop and
   tell me. Then run ./scripts/run_demo.sh in the background, logging to a file and
   recording its process ID (`echo $! > demo.pid`). Wait until the log shows "demo on
   http://127.0.0.1:8765" or `curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8765` returns 200. If the server
   process exits during startup (`kill -0 $(cat demo.pid)` fails), stop waiting and report the error from the log tail
   (no secrets). If image
   ojin-agora-worker:amd64 is missing the first run builds it: allow up to 10 minutes. A pydantic UserWarning is harmless.
   Only after the log line or the 200 appears, and once a listener exists (poll `lsof -t -iTCP:8765 -sTCP:LISTEN` until it
   prints a PID, up to 30 s), confirm this server owns the port: `kill -0 $(cat demo.pid)` succeeds and that PID is the
   recorded one or its child (`ps -o ppid= -p <pid>`); otherwise stop and tell me.
5. Open http://127.0.0.1:8765. A headless browser needs Chromium flags --use-fake-device-for-media-stream
   --use-fake-ui-for-media-stream --autoplay-policy=no-user-gesture-required. Click #start. The first start can take up to a
   minute (#wakeSecs counts the wait). Success: #sessionStatus reads "live: talk to the avatar" and #debug contains
   "first video frame: yes". Time to first frame = seconds from the click to that text (poll every second, for at most 90 s; if it has not appeared by then, record the step as failed with the #sessionStatus and #debug text, no secrets, and go to step 7). The server log line `session s1: channel ojin-demo-<hex>, agent <id>` names the channel: record it.
6. Greeting proof: the server log after Stop (below) is the evidence. Optional supporting evidence: worker log
   evidence/demo/worker-*.log (newest) may contain "feeding ... s of held agent audio"; its absence is not a failure. After
   Stop (step 7) the server log also shows "agent history ... assistant: 'Hello..." with the agent's greeting.
7. If a first frame appeared, stay live for 30 s after it so the greeting plays, then click #stop; if none appeared (step 5 timed out), click #stop immediately, with no wait (#stop is disabled until the server returns a session id, so wait until it is enabled; if the start
   failed and it never enables, kill the server by its recorded PID instead). Check `docker ps -a --filter ancestor=ojin-agora-worker:amd64` lists nothing. Then verify the Agora
   agent separately: the server log from Stop must show the agent's leave call succeeding (an httpx line for
   `.../agents/<id>/leave` with a 2xx status) and no "teardown step failed" warning; the "agent history" lines come
   just before it. Then stop the server with `kill $(cat demo.pid)`. If the leave line is missing or not 2xx, or a teardown warning is present, do
   not pass cleanup: report the Agora session as unverified and possibly still active (there is no automatic
   cleanup to rely on), and tell me to check the Agora console.
8. Report: pass or fail per step (cleanup passes only if both the worker and the Agora agent are confirmed gone),
   seconds from Start to first avatar frame, and any error text (without secrets).
Before you click Start, tell me: the demo server writes the conversation (what I and the agent say) to its log at
Stop, and you will read that log, so the text enters this agent session and goes to its model provider. The speech
itself is also processed by Agora and Ojin. The demo also keeps worker logs and any recorded audio locally in evidence/demo/ in the clone; tell me they can be deleted with `rm -rf evidence/demo`. Do not quote the conversation in the report beyond the greeting.
This starts paid Agora and Ojin sessions for a minute or two; that is expected.
```

</details>

## How it works

- The Agora agent runs without an avatar (uid 1) and speaks into the channel as usual.
- A bridge worker (one Docker container per session) joins as uid 2, sends the agent's audio to an Ojin avatar session and publishes the avatar video and matching audio back.
- The demo page joins as uid 100, publishes your microphone and plays uid 2 only.
- Agora's own `generic` avatar vendor route does not work for this, so the avatar is a participant. Details: [`docs/no-vendor-route.md`](docs/no-vendor-route.md).

## Prerequisites

- macOS or Linux, Docker running, [`uv`](https://docs.astral.sh/uv/) (Python 3.11+), git, lsof. On Apple silicon the worker runs as an emulated `linux/amd64` container, so build and boot are slower.
- A current browser with a microphone.
- Agora and Ojin keys (next section).

## Get your keys

- **Agora App ID and App Certificate:** in the [Agora console](https://console.agora.io), create or open a project with Conversational AI enabled ([guide](https://docs.agora.io/en/conversational-ai/get-started/manage-agora-account), [quickstart](https://docs.agora.io/en/conversational-ai/get-started/quickstart)). The demo uses Agora-managed STT, TTS and LLM. Check Agora pricing first.
- **Ojin API key:** create one under **API Keys** at <https://ojin.ai/signin> ([guide](https://docs.ojin.ai/getting-started/authentication.md); shown once). Set it as `OJIN_API_KEY`.
- **Ojin face (required):** there is no default. Choose or create a face in the [Ojin dashboard](https://ojin.ai/dashboard) ([models docs](https://docs.ojin.ai/models/human-presence.md)), copy its **Model Config ID** (Human Portrait or Human Presence, **Configs**) and set it as `OJIN_FACE_CONFIG_ID`. This is the model API's configuration ID, not the ID of a Human Agent.

## Quickstart

```bash
git clone https://github.com/ojinai/agora-ojin-bridge && cd agora-ojin-bridge
cp .env.example .env     # then fill in the four values in your editor
./scripts/run_demo.sh
```

The script checks `.env` (names only, never values), builds the worker image if missing, runs `uv sync` and starts the server. Open <http://127.0.0.1:8765>, click **Start**, allow the microphone and wait for the avatar; the agent greets you first. A cold start takes about 20 to 45 s to the first frame, plus the image build on the first run. A pydantic `UserWarning` at start is harmless.

On Stop the server writes the conversation to its local log, and the speech is processed by Agora and Ojin, so do not say anything you would not want logged. Worker logs and any recorded audio stay in `evidence/demo/`; delete them with `rm -rf evidence/demo`.

Manual route: `uv sync`, `docker build --platform linux/amd64 -t ojin-agora-worker:amd64 -f docker/Dockerfile .`, then `AGORA_CAPTURE_APPROVED=yes uv run python scripts/demo_server.py --live`. That variable and `--live` are a safety switch, because the server starts paid sessions. Offline check, no keys: `uv run pytest -q`.

The worker is also a Python package (not on PyPI): `pip install ".[worker]"` gives the `ojin-agora-worker` command, and `".[demo]"` adds the demo server's Agora SDK. The Agora server SDK is Linux-only, so on macOS the worker runs in the image. For a hand-run worker see [`docs/agora/ojin.mdx`](docs/agora/ojin.mdx).

## Environment variables

Put values in `.env` (git-ignored; copy of [`.env.example`](.env.example)). Scripts read them by name and never print them.

| Name | Required | What |
| --- | --- | --- |
| `AGORA_APP_ID` | yes | Agora project App ID |
| `AGORA_APP_CERTIFICATE` | yes | Agora primary App Certificate |
| `OJIN_API_KEY` | yes | Ojin API key |
| `OJIN_FACE_CONFIG_ID` | yes | Config id of the Ojin face to render (from the dashboard; no default) |
| `OJIN_WS_URL` | no | Ojin realtime endpoint; default `wss://models.ojin.ai/realtime` |
| `AGORA_ENV_SECRETS_FILE` | no | Keys file; default `.env` in the repo root |
| `AGORA_CAPTURE_APPROVED` | no | Must be `yes` (with `--live`) before anything paid starts |

Tuning knobs (`WORKER_*`, `AGORA_*`) are in `docs/no-vendor-route.md` and `docs/demo.md`. A session ends after 10 minutes.

## Stopping

Click **Stop**, or press Ctrl+C in the server's terminal. Both try to tear down the agent and remove the container, but cleanup is not guaranteed (closing the tab is not enough). Check:

```bash
docker ps --filter ancestor=ojin-agora-worker:amd64   # should list nothing
```

If a container is left, run `docker rm -f <id>`. The Agora agent is a separate resource: confirm in the Agora console that it has stopped, and resolve any failed cleanup.

## Known limits

- **Local, one session at a time.** Bound to `127.0.0.1`, no authentication, no hosting or scaling.
- **Faces.** Only a small number of Ojin faces have been run so far.
- **Start-up.** The first start can take up to a minute; the avatar greets you once it's ready.
- **Idle gap.** The Ojin session closes after 25 s without avatar speech and reopens when you talk; the first reply after a quiet stretch took 4 to 16 s (7 Dec 2026, five measurements).
- **Barge-in.** Talking over the avatar cancels its utterance. A cough can pause the agent for a few seconds. Agora's speaker lock is off by default (`AGORA_SAL=locking` turns it on; it ignored a person's first questions on 7 Dec 2026).
- **Frame rate.** On Apple silicon 22 to 24 fps was seen (25 published); audio is delayed 140 ms to match the video.
- **Audio only.** No text path.
- **Vendor route is dead.** Agora's `generic` avatar vendor never receives the agent's TTS audio, so `vendor.py` and the capture stub are kept only for the record.
- **Not yet measured.** Sessions beyond 10 minutes, other browsers, native Linux and cost per minute. A session uses Agora ConvoAI and RTC minutes plus Ojin credits.
- **Agora SDK licence.** The server SDK's native libraries ship no licence text; this matters only if you host this for others.

## Tests and layout

```bash
uv run pytest -q                       # offline, fakes only
uv run ruff check . && uv run ruff format --check .
uv run python scripts/check_demo.py    # offline check of the browser page
```

- Session manager: `manager.py`, `adapters.py`. Bridge worker: `bridge_worker.py`, `bridge.py`, `media.py`.
- Demo server and page: `demo_server.py`, `scripts/demo_server.py`, `demo/`. Scripted live run: `scripts/live_m3.py`, `viewer.py`, `av_record.py`.
- Dead vendor route: `vendor.py`, `capture.py`. Worker image: `docker/Dockerfile`.
- Docs: [`docs/no-vendor-route.md`](docs/no-vendor-route.md), [`docs/demo.md`](docs/demo.md), [`docs/observed-contract.md`](docs/observed-contract.md), [`docs/agora/ojin.mdx`](docs/agora/ojin.mdx).

## Licence and status

BSD 2-Clause (see LICENSE). It works alongside Agora's Conversational AI Platform; the avatar joins the channel as a participant.
