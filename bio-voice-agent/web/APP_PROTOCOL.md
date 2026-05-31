# APP PROTOCOL — letting the agent act inside your app

This is the **second command channel** the agent emits, alongside the
[VIEWER PROTOCOL](VIEWER_PROTOCOL.md). Where viewer commands drive a molecular
viewer, **app actions let the agent act inside a host app** — typically a
Unity/MR scene where the agent has an avatar: walk over, look at you, point at
what it's describing, gesture, and trigger app-specific actions.

It is **decoupled exactly like the viewer protocol**: the agent never knows your
specific app. It emits generic actions; *your app* maps each one onto its own
avatar, anchors, and animations. Targets, gesture names, and event names are
**free strings you define** — the agent only uses names you (or the user) tell
it about, and your app ignores anything it can't map.

## Wire format

Server → client, interleaved in the same stream as `token` / `viewer` / `audio`:

```json
{ "type": "app", "action": "avatar_point_at", "args": { "target": "display" }, "id": 7 }
```

On **`/chat`** the agent waits for an ack (so it narrates honestly — see below);
reply with the action's `id`:

```json
{ "type": "app_ack", "id": 7, "action": "avatar_point_at", "ok": true }
```

- `ok: true` = **accepted/started** (NOT "finished" — don't make a 4-second walk
  animation hold the ack; ack as soon as you've begun it).
- `ok: false` (+ optional `"error"`) = your app doesn't support that action. The
  agent is told plainly and won't pretend it worked.
- If you never ack, the agent waits ~8 s then proceeds unsure. Apps with **no**
  avatar (e.g. the bundled web page) should ack `ok: true` immediately.

On **`/sonic`** (Nova 2 Sonic, real-time) app actions are **fire-and-forget** —
no ack; just perform them when they arrive.

## Actions (first version)

| action | args | meaning |
|---|---|---|
| `avatar_goto`      | `{target?, position?:[x,y,z], speed?}` | move the avatar to a named spot or coordinates |
| `avatar_look_at`   | `{target?, position?:[x,y,z]}` | turn the avatar's gaze toward something |
| `avatar_point_at`  | `{target?, position?:[x,y,z]}` | point a hand at something (pairs with "look at *this*") |
| `avatar_gesture`   | `{name, target?}` | play an emote: `wave`, `nod`, `shrug`, `think`, `beckon`, `celebrate`, … |
| `app_event`        | `{name, params?}` | **escape hatch** — any app-specific action; your app decides what each `name` does |

**`target`** is a free string your app resolves to a place/thing — e.g.
`"the user"`, `"display"`, `"whiteboard"`. Give **either** `target` **or**
`position` (`[x, y, z]` world coordinates). `app_event` is how you add anything
this table doesn't cover (`"open_panel"`, `"next_slide"`, `"spawn_model"`, …)
without changing the protocol — tell the user/agent the names you support.

## Implementing it (Unity)

Implement **`IAgentActions`** (defined in `../clients/unity/AgentClient.cs`,
sibling to `IMolViewer`) and assign it on `AgentClient` (`/chat`) and/or
`NovaSonicClient` (`/sonic`):

```csharp
public class MyAvatar : MonoBehaviour, IAgentActions
{
    public bool HandleAgentAction(string action, JObject args)
    {
        switch (action)
        {
            case "avatar_goto":     return WalkTo(ResolveTarget(args));
            case "avatar_look_at":  return Gaze(ResolveTarget(args));
            case "avatar_point_at": return Point(ResolveTarget(args));
            case "avatar_gesture":  return Emote((string)args["name"]);
            case "app_event":       return RunEvent((string)args["name"], (JObject)args["params"]);
            default: return false;   // unknown -> agent told it's unsupported
        }
    }
}
// client.actions = myAvatar;   // (or assign actionsBehaviour in the inspector)
```

`HandleAgentAction` is called on the **main thread** (both clients pump the WS in
`Update()`), so it's safe to touch Transforms, the `Animator`, `NavMeshAgent`,
etc. directly. Return `true` once you've **started** the action.

## Where this lives in the code

- **Agent brain** (`agent/agent_core.py` → `_app_tools`): the Strands `@tool`s the
  Claude brain calls; wired in via `build_agent(..., emit_app=...)`.
- **Speech brain** (`agent/tool_bridge.py` → `app_tool_specs` + `_APP_ROUTES`): the
  same actions as Nova 2 Sonic tool specs + dispatch.
- **Transport** (`agent/server.py`): `emit_app` over `/chat` (ack'd, same id space
  as viewer) and `/sonic` (fire-and-forget).

This is the **agent → app (push)** direction. The complementary **app → agent**
direction (the agent *querying* your scene / reading a selection / grabbing a
screenshot for vision) is designed in `../clients/unity/UNITY_MCP_PLAN.md`.
