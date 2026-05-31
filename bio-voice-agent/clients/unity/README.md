# Unity client for the structural-biology agent

`AgentClient.cs` is a drop-in Unity client: it connects to the agent over
WebSocket, sends text turns, and routes the streamed events (reply text, TTS
audio, and **viewer commands**) — you render the viewer commands on your own 3D
molecular viewer.

## Setup
1. Add the dependencies via Package Manager:
   - **NativeWebSocket** — `https://github.com/endel/NativeWebSocket` (works in editor, standalone, WebGL, MR).
   - **Newtonsoft.Json** — package `com.unity.nuget.newtonsoft-json`.
2. Drop `AgentClient.cs` into your project.
3. Implement `IMolViewer.HandleViewerCommand(command, args)` on your viewer
   (map the commands in `../../web/VIEWER_PROTOCOL.md` to your renderer).

## Wire it up
```csharp
var client = gameObject.AddComponent<AgentClient>();
client.agentUrl = "ws://localhost:8000/chat";   // or wss://<host>/chat when deployed
client.viewer   = myMolViewer;                    // your IMolViewer
client.OnToken     += chunk => transcript.Append(chunk);
client.OnAudioClip += clip  => audioSource.PlayOneShot(clip);   // cloned voice = WAV
client.OnError     += msg   => Debug.LogWarning(msg);
await client.Connect();
client.SendUserText("Show me PDB 1UBQ and explain it.");
```

## Notes
- **Viewer commands**: `load_structure` (opt. `assembly`), `set_representation`,
  `set_color`, `focus`, `highlight`, `set_camera`, `rotate`, `spin`,
  `set_background`, `clip`, `reset`. Full schema + selection specs in
  `../../web/VIEWER_PROTOCOL.md`; the full event protocol in `../../AGENT_API.md`.
- **Audio**: the cloned ("Art Olson") voice streams as 16-bit PCM **WAV** →
  `AgentClient` decodes it to an `AudioClip`. Polly audio is MP3, which Unity
  can't decode from memory without a plugin — request the cloned/Auto voice
  (`client.SetVoice("cloned")`) for in-Unity playback.
- **Barge-in**: call `client.Interrupt()` (and stop your `AudioSource`) when the
  user starts a new turn, for a responsive feel.
- **Simpler path**: for request/response without streaming/voice, POST
  `{"text":"…"}` to `http://<host>/agent/once` → `{text, viewer_commands[]}`.

## Real-time voice: `NovaSonicClient.cs` (Amazon Nova 2 Sonic)

`AgentClient.cs` talks to `/chat` (text in, Polly/cloned audio out). For **real-time
speech-to-speech** use `NovaSonicClient.cs`, which talks to the **`/sonic`** endpoint:
push-to-talk mic → one bidirectional stream that listens, thinks, speaks, and emits
the **same viewer commands + tool calls**. (Backend: `../../SONIC.md`.)

```csharp
var sonic = gameObject.AddComponent<NovaSonicClient>();   // needs an AudioSource
sonic.sonicUrl = "ws://192.168.1.170:8000/sonic";          // your host's LAN IP
sonic.viewer   = myMolViewer;                               // same IMolViewer
sonic.OnTranscript += t => Debug.Log("heard: " + t);
sonic.OnToken      += t => transcript.Append(t);
sonic.OnTool       += (name, rec) => Debug.Log("tool: " + name);
// wire your trigger button:  press -> sonic.StartTalk();  release -> sonic.StopTalk();
```

Notes / gotchas (handled in the client, but know them):
- **Audio out** = one streaming `AudioClip` fed from a ring buffer (24 kHz). Barge-in
  = `sonic.FlushPlayback()`.
- **Mic rate**: Unity often ignores the requested 16 kHz and records at the device
  rate; the client reads the actual rate and resamples to 16 kHz before sending.
- **Mic permission** is requested at start (Quest/Android also needs the manifest entry).
- **Session length**: Nova caps a connection at ~8 min; the client auto-reconnects, but
  a reconnect starts a fresh Nova session (context resets) until the server adds the
  documented continuation pattern.
- **Audio just works here** (raw PCM, no MP3 decode) — unlike `/chat`, which needs the
  cloned WAV voice for in-Unity playback.
- **Unity-untested**: the `/sonic` wire protocol is server-verified; the C# glue (mic,
  ring buffer) hasn't been compiled in Unity yet.

## Letting the agent act in your app (avatar + actions)

Both clients can also receive **app actions** — the agent moving/orienting/
gesturing its avatar and triggering app-specific actions — not just viewer
commands. Implement **`IAgentActions`** (in `AgentClient.cs`, sibling to
`IMolViewer`) and assign it:

```csharp
public class ArtAvatar : MonoBehaviour, IAgentActions
{
    public bool HandleAgentAction(string action, JObject args)
    {
        switch (action) {
            case "avatar_goto":     return WalkTo(args);    // {target} or {position:[x,y,z]}
            case "avatar_look_at":  return Gaze(args);
            case "avatar_point_at": return Point(args);
            case "avatar_gesture":  return Emote((string)args["name"]);   // wave/nod/think/…
            case "app_event":       return Run((string)args["name"], (JObject)args["params"]);
            default: return false;  // unknown → agent is told it's unsupported
        }
    }
}
sonic.actions = myAvatar;   // and/or  agentClient.actions = myAvatar;
```

Called on the **main thread** (safe to touch Transforms/Animator/NavMeshAgent).
Return `true` once you've **started** the action. `target` is a free string YOUR
app maps to a place/thing (`"the user"`, `"display"`); `app_event` is the escape
hatch for anything else. Full contract + wire format: **`../../web/APP_PROTOCOL.md`**.

This is what makes the agent **embodied** — "walk over and point at the binding
site" becomes `avatar_goto` + `avatar_point_at`, while it keeps narrating in voice.

## Querying Unity *from* the agent (Unity as a tool surface)

Today the agent **pushes** viewer commands and Unity renders them (one-way). To let
the agent **call into** Unity and get answers back (scene state, current selection, a
screenshot for the vision model), see **`UNITY_MCP_PLAN.md`** — it opens with the key
fork (a lightweight remote-tool channel over the WebSocket you already hold, vs. Unity
hosting a full MCP server) before any code.
