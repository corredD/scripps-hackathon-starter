# bio-voice-agent — architecture

A decoupled **cloud agent service** (its own API) that any client can call. Two
frontends today — a **web page** and a **Unity / mixed-reality app** — talk to the
same backend over WebSockets. The agent reasons (Claude via Strands, or Nova
Sonic for full speech↔speech), calls data tools, and **pushes commands back** to
whichever client is connected: it drives a Mol\* viewer, can act through an
avatar, and streams synthesized speech.

```mermaid
flowchart TB
  subgraph FE["Frontends"]
    direction LR
    WEB["🌐 Web app (browser)<br/>web/index.html · client.js · viewer.js<br/>Mol* via vendored molstar-proto build<br/>mic (PTT + VAD) · barge-in · voice dropdown"]
    UNITY["🎮 Unity / MR app  (C# untested)<br/>clients/unity AgentClient.cs · NovaSonicClient.cs<br/>IMolViewer (Mol*) + IAgentActions (avatar)"]
  end

  subgraph SRV["Agent service — agent/server.py  (FastAPI :8000)"]
    direction LR
    CHAT["/chat  (WebSocket) — primary path<br/>text+mic in · streamed text · per-clause audio out<br/>viewer + app cmds · barge-in · [emph] glow markup"]
    SONIC["/sonic  (WebSocket)<br/>full speech ↔ speech"]
    ONCE["/agent/once  (POST)<br/>one-shot, non-streaming"]
  end

  subgraph BRAIN["Reasoning"]
    direction LR
    STRANDS["Strands Agent → Bedrock Claude<br/>fresh per-turn · streaming · prompt cache"]
    NOVA["Amazon Nova 2 Sonic<br/>amazon.nova-sonic-v1:0 (S2S)"]
  end

  subgraph TOOLS["Tools  (agent_core.py · tool_bridge.py)"]
    direction LR
    DATA["Data tools<br/>PDB · AlphaFold · ChEMBL · PubMed"]
    VIEW["Viewer-control (16)<br/>load · representation · color · focus<br/>highlight · emphasize · rotate · spin · clip<br/>measure · label · show_symmetry · animate"]
    APP["App / avatar<br/>goto · look_at · point_at · gesture · app_event"]
    BLEND["Blender MCP (optional)"]
  end

  subgraph SPEECH["Speech"]
    direction LR
    POLLY["Amazon Polly<br/>instant filler + fallback + generative"]
    QWEN["Qwen3-TTS clone 'Art'<br/>GPU box g6e/L40S :8800<br/>via EICE SSH tunnel"]
    STT["Amazon Transcribe<br/>mic → text"]
  end

  EXT["RCSB · EBI/AlphaFold · ChEMBL · NCBI/PubMed  (HTTPS)"]
  BEDROCK["AWS Bedrock"]

  WEB <-->|WS| CHAT
  UNITY <-->|WS| CHAT
  WEB <-->|WS| SONIC
  UNITY <-->|WS| SONIC

  CHAT --> STRANDS
  ONCE --> STRANDS
  SONIC --> NOVA
  STRANDS --> TOOLS
  NOVA --> TOOLS

  DATA -->|HTTPS| EXT
  STRANDS --> BEDROCK
  NOVA --> BEDROCK

  CHAT -.->|STT| STT
  CHAT -.->|TTS clause stream| POLLY
  CHAT -.->|TTS| QWEN

  VIEW ==>|viewer protocol JSON + ack| WEB
  VIEW ==>|viewer protocol JSON + ack| UNITY
  APP ==>|app protocol JSON + ack| UNITY
  POLLY -.->|audio b64| WEB
  QWEN  -.->|audio b64| WEB

  classDef ext fill:#2d2d2d,stroke:#888,color:#ddd;
  class EXT,BEDROCK ext;
```

## How a turn flows (`/chat`)

1. Client sends `user_text`, or mic audio (`user_audio`) → **Transcribe** → text.
2. Server starts a **fresh per-turn Strands agent** (Bedrock/Claude); barge-in or
   a new input supersedes any running turn.
3. Agent streams reply text; it may call **data tools** (HTTP) and **viewer/app
   tools** that push `{type:"viewer"|"app", …}` commands the client renders, then
   acks (`viewer_ack`/`app_ack`) so the agent knows what actually rendered.
4. Reply text is split into clauses and synthesized → `{type:"audio"}` events.
   Inline `[emph:…]` markup rides each clip so the Mol\* **glow tracks the spoken
   words**.

## Speech paths

- **Polly** — managed; the instant filler and the safety fallback (`auto` voice).
- **Qwen3-TTS "Art"** — self-hosted cloned voice on a GPU box, reached at
  `localhost:8800` through an EICE SSH tunnel; ~2× realtime (Polly filler masks
  the lead). In "Art mode" (`cloned` voice) Polly is fully bypassed.
- **Nova 2 Sonic** (`/sonic`) — a *separate* brain doing ASR+reasoning+TTS in one
  bidirectional stream; drives the same viewer/app surfaces via the
  provider-agnostic `ToolBridge`.

## Status notes

- **Web frontend** — working & browser-verified (chat, Mol\* MVS rendering, mic,
  barge-in, cloned voice, viewer commands incl. set_color + symmetry axes).
- **Unity frontend** — protocol/server side verified; the **C# is not yet
  compiled/tested**. `UNITY_MCP_PLAN.md` covers the app→agent query direction.
- Protocols: `web/VIEWER_PROTOCOL.md`, `web/APP_PROTOCOL.md`; full API in
  `AGENT_API.md`; Sonic in `SONIC.md`.
