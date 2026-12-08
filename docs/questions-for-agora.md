# Questions for Agora (Ojin avatar vendor)

Answered by live capture on 27 Nov 2026: Agora sends `POST <api_base_url>/session/start` with `x-api-key: <vendor api_key>` and a JSON body (`avatar_id`, `quality`, `version`, `video_encoding`, `activity_idle_timeout`, `area`, `agora_settings` {`app_id`, `token`, `channel`, `uid`, `enable_string_uid`}, `agora_agent_id`). A `200 {}` response counted as success.

Still open:

1. What response body do you expect from `/session/start` (a session id, a status, anything you read)? Is `{}` officially fine?
2. (Observed: no vendor call at all on agent stop.) Is there ever a stop/teardown call to the vendor (idle timeout, errors)? If not, how should a vendor learn a session ended? Original question: how is stop signalled to the vendor (verb, path, session id source)? Do you call it on every teardown, including idle timeout and errors?
3. How are errors signalled by the vendor, and which statuses do you retry? What timeout applies to `/session/start`?
4. How are interruptions signalled to the avatar vendor?
5. Does the avatar subscribe to the agent's TTS audio in the channel (which track, which sample rate), or receive audio another way? Must it republish audio, or only video?
6. What video spec (resolution, frame rate) and startup and latency budget apply, given `video_encoding` H264 or VP8 and `quality`? Which values of `quality`, `area` and `version` exist?
7. What are the SDK terms and concurrency limits inside a vendor-hosted service (one instance per process)? What is the listing process for a new avatar vendor, and are test credits available?

- With a generic avatar vendor, how does the engine deliver the agent's TTS audio to the vendor (HTTP or websocket call on `api_base_url`, RTC, other), and what must the `/session/start` response contain for that to begin? In our tests only `/session/start` was called, the agent's audio track stayed muted in the channel, and no audio reached a worker joined as `agora_uid`.
- What audio format does the engine send (sample rate, encoding)?
