# Plan: Unity as a tool surface for the agent

> **Scope note.** The agent → app **push** direction now exists in two families:
> viewer commands (`load_structure`, `focus`, …) AND **app actions** (`avatar_goto`,
> `avatar_point_at`, `avatar_gesture`, `app_event`) — see `../../web/APP_PROTOCOL.md`
> and `IAgentActions`. That already lets the agent act in the app and drive its
> avatar. **This plan is the remaining piece: the app → agent direction** — letting
> the agent *call into* the running Unity/MR app and get a **result back**.

Today the agent is **one-way**: it pushes viewer commands (`load_structure`,
`focus`, …) and app actions over the WebSocket and Unity renders/performs them —
Unity never answers back. This plan is about the **other direction**: letting the
agent (and optionally any MCP client) **call into the running Unity/MR app and get
a result** — query the scene, read the current selection, grab a screenshot,
confirm an action happened.

This is a plan, not code. Read the fork first; it determines everything else.

---

## The fork: who needs to call Unity?

### Option A — Remote-tool channel over the WebSocket Unity already holds  ✅ recommended

Unity is reached **only by this agent**, so don't host an inbound server on the
headset at all. Generalize the **ack round-trip already built for `/chat`**
(`emit_viewer` sends a command tagged with an `id` and blocks on the client's
`viewer_ack` by id) into a generic, value-returning tool call over the same
outbound socket:

```
agent ──► {"type":"tool_call","id":7,"name":"get_selection","args":{}}
Unity ──► {"type":"tool_result","id":7,"result":{"chain":"A","resi":[40,76]}}
```

- **Agent side:** wrap each remote tool as a Strands `@tool` closure that emits the
  `tool_call` and waits on the matching `tool_result` (id-correlated, short timeout)
  — *the exact machinery in `server.py:emit_viewer`/`viewer_ack`, just returning a
  payload instead of an ok/error.* For Nova Sonic, register the same tools as
  `tool_bridge` specs. One implementation feeds both brains.
- **Unity side:** handle `tool_call` in `OnMessage`, marshal to the main thread
  (see constraints), run it, send `tool_result`.
- **Why this is the default:** no inbound networking to the headset, no NAT/mDNS
  discovery, no HTTP-server-on-Android problem (below), and it reuses a pattern
  that already works in this repo. It is **not** MCP on the wire, but it gives the
  agent the same capability (callable Unity tools with return values).

### Option B — Unity hosts a real MCP server

Choose this **only if non-agent MCP clients** (Claude Desktop, another orchestrator)
must drive Unity directly, the way `blender-mcp` exposes Blender.

- **Transport:** MCP **Streamable HTTP** (the current standard; SSE is legacy).
  Unity serves it on the headset's IP; the agent connects as an MCP client.
- **HTTP server gotcha:** `System.Net.HttpListener` is **unreliable under IL2CPP /
  on Android (Quest)**. Plan on a `TcpListener`-based minimal HTTP server or a
  third-party embedded server (e.g. a lightweight C# HTTP lib that works on IL2CPP).
- **Agent wiring is different from blender-mcp.** blender-mcp uses
  `stdio_client(StdioServerParameters(...))`. A networked Unity MCP needs the
  **HTTP/streamable-HTTP** MCP client constructor instead — do **not** copy the
  stdio block in `server.py`. Gate it behind `UNITY_MCP=1` + `UNITY_MCP_URL`, then
  `list_tools_sync()` → pass as `extra_tools` to `build_agent` (and into
  `tool_bridge` for Nova), mirroring how Blender is wired.
- **Cost:** an embedded networked server in the MR app, lifecycle/port/firewall
  management, and auth (below). Heavier; defer unless the multi-client need is real.

**Recommendation:** start with **A**. It unlocks query/confirm/vision now with
minimal new surface. Promote to **B** only when something other than this agent
needs to call Unity.

---

## Constraints that apply to BOTH options

1. **Main-thread marshaling.** A tool call arrives off the main thread (WS or HTTP
   worker). Unity APIs (`Microphone`, `Camera`, instantiation, `ScreenCapture`) are
   **main-thread only**. Push the request to a `ConcurrentQueue<PendingCall>`, drain
   it in `Update()`, execute, set a result (via `TaskCompletionSource` or a callback),
   then send the reply. Never touch Unity objects from the socket/HTTP thread.

2. **Tool surface = read-back, not a re-push.** Re-exposing `load_structure` etc. is
   redundant with the viewer-command push that already works. What a callable layer
   *uniquely* buys you is **answers**:

   | tool | returns | why it matters |
   |---|---|---|
   | `get_scene_state` | loaded structures, reps, colors | the agent reasons about what's actually shown |
   | `get_selection` | what the user grabbed/pointed at in MR | "tell me about *this*" works |
   | `get_camera` | target/position/up | agent can resume or describe the viewpoint |
   | `screenshot` | PNG/JPEG (base64) of the viewport | **feeds the vision model** |
   | `confirm_last` | did the last pushed command render? | truthful narration (no "assuming success") |

3. **Screenshot → vision.** `screenshot` is the feed for the `analyze_image()` stub
   left in `agent/sonic.py`: the agent calls `screenshot`, passes the image to a
   vision model (Nova multimodal or Claude vision), and the description comes back as
   a context turn (`session.send_text`) so Sonic can talk about what's on screen. This
   is the single highest-value tool — it closes the loop from "agent drives the view"
   to "agent *sees* the view."

4. **Auth.** Even on a LAN, require a shared token (header for B, a `hello` field for
   A) so a random device can't drive the headset. Don't ship it open.

---

## Suggested phasing

1. **A-1:** add `tool_call`/`tool_result` to `NovaSonicClient` + `AgentClient`, with a
   `ConcurrentQueue` drained in `Update()`. Implement `get_selection` + `screenshot`
   first (highest value).
2. **A-2:** agent-side generic remote-tool wrapper (one closure factory feeding both
   the Strands `@tool` list and `tool_bridge` specs); wire `screenshot` into the
   vision path (`analyze_image`).
3. **B (optional, later):** only if a non-agent MCP client appears — add the
   `TcpListener` MCP-over-HTTP server in Unity and the HTTP `MCPClient` wiring in
   `server.py`.

## Touch list when implementing

- `clients/unity/NovaSonicClient.cs`, `clients/unity/AgentClient.cs` — handle
  `tool_call`, main-thread queue, `tool_result`.
- `agent/server.py` — generic remote-tool closures over the existing ack machinery
  (generalize `emit_viewer`/`viewer_ack` to carry a `result` payload).
- `agent/tool_bridge.py` — register the same tools as Nova specs + dispatch.
- `agent/sonic.py` — wire `screenshot` → `analyze_image()` (vision).
