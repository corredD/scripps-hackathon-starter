# Nova 2 Sonic speech-to-speech backend

A second, **modular** voice backend alongside the existing `/chat` (Strands +
Claude + Polly) path. **Amazon Nova 2 Sonic** (`amazon.nova-2-sonic-v1:0`) does
ASR + reasoning + TTS in a single Bedrock bidirectional stream, and its
function-calling drives the **same Mol\* viewer and Blender** surfaces through a
provider-agnostic tool bridge. `/chat` is untouched.

```
 browser (sonic.html)  ──ws──►  /sonic  ──►  NovaSonicSession ──► Bedrock Nova 2 Sonic
   push-to-talk 16k PCM         (server.py)      (sonic.py)            (bidirectional)
   ◄── token / transcript ──────┘   │  toolUse ─► ToolBridge.dispatch ─┐
   ◄── 24k PCM audio ───────────────┘            (tool_bridge.py)      ├─ emit viewer cmd ─► Mol*
   ◄── viewer cmd / tool log ───────────────────────────────────────  └─ blender-mcp (optional)
```

## Files

| file | what it is |
|---|---|
| `agent/sonic.py` | `NovaSonicSession` — wraps the bidirectional stream (events, audio, tool-use round-trip). Transport-agnostic. Has a headless smoke test. |
| `agent/tool_bridge.py` | Provider-agnostic tool **specs** (Bedrock `toolSpec`) + `ToolBridge.dispatch` that runs viewer/Blender calls or **logs unknown/unsafe ones without executing**. Single source of truth for the tool vocabulary. |
| `agent/server.py` | adds the `/sonic` WebSocket endpoint and a `/sonic-ui` page route. `/chat` unchanged. |
| `web/sonic.html`, `web/sonic_client.js` | minimal push-to-talk test page; reuses `viewer.js` for Mol\*. |

## Setup

```bash
# The bidirectional API is NOT in boto3 — install the experimental SDK:
pip install aws-sdk-bedrock-runtime          # pulls smithy-aws-core + awscrt
# ffmpeg must be on PATH (used by the smoke test to make a PCM clip).
```

Configuration is **env-only** (nothing hardcoded): `NOVA_SONIC_MODEL_ID`,
`NOVA_SONIC_REGION` (falls back to `AWS_REGION`), `NOVA_SONIC_VOICE_ID`. Credentials
come from your SSO profile / EC2 instance role via boto3 and are bridged into the
env-credential resolver the SDK needs — no keys in code. See `.env.example`.

## Run + test

```bash
AWS_PROFILE=Hackathon-127696279288 AWS_REGION=us-west-2 \
  uv run --with 'boto3,fastapi,uvicorn,websockets,strands-agents,aws-sdk-bedrock-runtime' \
  agent/server.py --port 8000
```

- **Headless end-to-end check** (no browser; speaks a request as audio and asserts
  assistant text + output audio + a `load_structure` tool call reach the viewer):
  ```bash
  AWS_PROFILE=… AWS_REGION=us-west-2 \
    uv run --with 'aws-sdk-bedrock-runtime,boto3' python agent/sonic.py
  ```
- **Browser:** open `http://127.0.0.1:8000/sonic-ui`, **hold 🎤 (or spacebar)** and say
  e.g. *"Load ubiquitin, PDB 1UBQ, and color it by chain."* You'll hear the reply,
  see the transcript + reply text, the structure load in Mol\*, and every tool call
  logged. Mic needs a secure context (`localhost` is fine; remote needs HTTPS).

## Protocol (client ↔ `/sonic`)

Client→server: `{type:"audio_start"}`, `{type:"audio","pcm_b64":…}` (16 kHz mono
16-bit PCM), `{type:"audio_end"}`, `{type:"user_text","text":…}` (context only).
Server→client: `{type:"ready"}`, `{type:"transcript",…}`, `{type:"token",…}`,
`{type:"audio","audio_b64":…,"mime":"audio/lpcm","sampleRate":24000}`,
`{type:"viewer","command":…,"args":…}`, `{type:"tool",…}`, `{type:"error",…}`.

## What's real vs. mocked / logged-only

- **Real & verified live** (against `amazon.nova-2-sonic-v1:0` in us-west-2):
  bidirectional audio in/out, ASR transcript, assistant text + 24 kHz audio, and
  **tool-use → viewer**: a spoken *"load ubiquitin 1UBQ"* fires `load_structure`
  through `ToolBridge` to a viewer emit and the model confirms it.
- **Audio drives generation.** Nova 2 Sonic only responds to an **audio** turn
  (push-to-talk). Typed text is accepted as *context only* and never produces a
  spoken reply — that's a model behavior, not a bug. The UI reflects this.
- **Blender** (`BLENDER_MCP=1`): tool specs are advertised and calls routed to
  blender-mcp, but this path is **best-effort / untested in this session** (needs
  Blender + the addon running). With Blender absent, calls are **logged, not run**.
- **Unknown/unsafe tool calls** are logged and returned as `unsupported` (never
  blindly executed) — see `ToolBridge.dispatch`.

## Still to implement for full audio / vision

- **Barge-in:** Nova signals it via a `{ "interrupted" : true }` textOutput; the
  session detects it (`on_interrupt`) but the test UI doesn't yet stop playback +
  flush the queue on barge-in.
- **Session length:** Nova caps a connection at ~8 min; add the documented
  reconnect-and-continue pattern for long sessions.
- **Vision:** `sonic.analyze_image()` is a stub. A separate vision model (Nova
  multimodal or Claude vision on a viewer screenshot) would return a description
  injected as a context turn (`session.send_text`) so Sonic can discuss it — the
  speech path needs no change. This is the intended extension point.
- **Voice swap:** `NovaSonicSession` is isolated behind callbacks; a different
  speech model can replace it without touching `tool_bridge.py` or the viewer.
