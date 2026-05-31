# Agent API

The agent is a **client-agnostic service**: a web page, a Unity/MR app, or a
Python script all talk to it the same way. The brain is Claude on Bedrock
(structural-biology persona "Art Olson") with tools; it streams back text, TTS
audio, and **viewer commands** that the client renders on its own 3D viewer.

Base URL: the agent server (default `http://localhost:8000`; deployed behind TLS
it's `https://<host>` and the WebSocket is `wss://<host>`).

---

## WebSocket  `/chat`

Open `ws(s)://<host>/chat`. Exchange one JSON object per message. One WebSocket =
one conversation (the agent keeps history per connection).

### Client → server

| message | fields | meaning |
|---|---|---|
| `user_text` | `{ "type": "user_text", "text": "…" }` | A typed turn. (`"text"` also accepted as the type.) |
| `user_audio` | `{ "type": "user_audio", "audio_b64": "<base64>", "mime": "audio/webm" }` | A spoken turn — recorded audio (webm/opus, mp4, wav…); server transcribes with Amazon Transcribe. |
| `set_voice` | `{ "type": "set_voice", "backend": "cloned" \| "polly" \| "auto" }` | Choose the TTS voice (see `voices` event for what's available). |
| `interrupt` | `{ "type": "interrupt" }` | Barge-in: abandon the in-flight turn. |
| `viewer_ack` | `{ "type": "viewer_ack", "command": "…", "ok": true/false, "error": "…" }` | Report whether the client rendered a viewer command (telemetry; surfaces failures server-side). |

### Server → client (streamed, in order)

| event | fields | meaning |
|---|---|---|
| `voices` | `{ "type": "voices", "available": ["cloned","polly","auto"], "active": "…" }` | Sent on connect: which TTS backends exist + the current one. Populate your voice picker from this. |
| `transcript` | `{ "type": "transcript", "text": "…" }` | What STT heard (for `user_audio` turns). |
| `token` | `{ "type": "token", "text": "…" }` | A chunk of the spoken reply text (concatenate). |
| `viewer` | `{ "type": "viewer", "command": "…", "args": { … } }` | **A viewer command — render it.** See VIEWER_PROTOCOL.md. |
| `audio` | `{ "type": "audio", "mime": "audio/wav"\|"audio/mpeg", "audio_b64": "<base64>" }` | A TTS clip (one per clause). Decode + play in order. |
| `tool` | `{ "type": "tool", "name": "…" }` | A data lookup ran (UI hint). |
| `voice` | `{ "type": "voice", "active": "…" }` | Confirms a `set_voice` switch. |
| `interrupted` | `{ "type": "interrupted" }` | Ack of a barge-in. |
| `done` | `{ "type": "done" }` | Turn complete. |
| `error` | `{ "type": "error", "message": "…" }` | Something failed (non-fatal). |

### Semantics
- **Ordering:** events for a turn arrive in causal order — e.g. `viewer load_structure`
  before `viewer focus`, and `token`/`audio` interleaved with `viewer` as the agent talks.
- **Barge-in:** sending any new input (or `interrupt`) supersedes the running turn;
  late events from the old turn are dropped server-side. On barge-in, **stop your
  audio playback immediately** (client-side) for a responsive feel.
- **Audio:** base64 of a complete, playable clip (`mime` tells you the format —
  `audio/wav` for the cloned voice, `audio/mpeg` for Polly). Play clips in arrival order.
- **Viewer commands** are fire-and-forget; render best-effort and optionally send
  `viewer_ack` so failures are visible. A client that has no 3D viewer can ignore them.

---

## HTTP

- `GET /health` → `{ "status": "ok", "model": "…", "region": "…" }`
- `GET /` → the bundled web client (if `web/` is present).
- `POST /agent/once` with `{ "text": "…" }` → **non-streaming one-shot** for simple
  clients: `{ "text": "<full reply>", "viewer_commands": [ { "command": "…", "args": {…} }, … ] }`.
  No audio/streaming — good for a quick request/response integration.

---

## Viewer command vocabulary

The `viewer` events carry the command protocol documented in **VIEWER_PROTOCOL.md**:
`load_structure` (with optional `assembly`), `set_representation`, `set_color`,
`focus`, `highlight`, `set_camera`, `rotate`, `spin`, `set_background`, `clip`,
`reset`. Selections are small specs like `{"chain":"A"}`, `{"resi_range":[40,76]}`,
`{"ligand":"HEM"}`. The web client maps these to Mol* (see `web/viewer.js`); a
Unity client maps them to its own renderer (see `clients/unity/`).
