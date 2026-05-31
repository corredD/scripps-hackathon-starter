// AgentClient.cs — Unity reference client for the structural-biology agent.
//
// Connects to the agent over WebSocket, sends text turns, and routes the
// streamed events: spoken-reply text, TTS audio clips, and VIEWER COMMANDS that
// you render on your own 3D molecular viewer (implement IMolViewer).
//
// Protocol: see AGENT_API.md + VIEWER_PROTOCOL.md in this repo.
//
// Dependencies (Unity Package Manager):
//   • NativeWebSocket  — https://github.com/endel/NativeWebSocket  (editor/standalone/WebGL/MR)
//   • Newtonsoft.Json  — add package "com.unity.nuget.newtonsoft-json"
//
// Usage:
//   var go = new GameObject("Agent");
//   var client = go.AddComponent<AgentClient>();
//   client.agentUrl = "ws://localhost:8000/chat";   // or wss://<host>/chat
//   client.viewer   = myMolViewer;                   // your IMolViewer impl
//   client.OnToken += t => transcriptUI.Append(t);
//   await client.Connect();
//   client.SendUserText("Show me PDB 1UBQ and explain it.");

using System;
using System.Text;
using System.Threading.Tasks;
using UnityEngine;
using NativeWebSocket;
using Newtonsoft.Json.Linq;

/// Implement this on your molecular viewer. `command` is one of the
/// VIEWER_PROTOCOL.md commands; `args` is its JSON payload (read what you need).
/// Selections look like { "chain":"A" } / { "resi_range":[40,76] } / { "ligand":"HEM" }.
public interface IMolViewer
{
    void HandleViewerCommand(string command, JObject args);
}

/// Implement this to let the agent ACT inside your app — move/orient/gesture its
/// avatar and trigger app actions (the APP PROTOCOL; see ../../web/APP_PROTOCOL.md).
/// `action` is e.g. "avatar_goto" | "avatar_look_at" | "avatar_point_at" |
/// "avatar_gesture" | "app_event"; `args` is its JSON payload — targets are free
/// strings YOUR app maps to its anchors (e.g. "the user", "display") or a
/// {"position":[x,y,z]}. Return true if you handled/started it, false if your app
/// doesn't support that action (the agent is told honestly and won't pretend it worked).
public interface IAgentActions
{
    bool HandleAgentAction(string action, JObject args);
}

public class AgentClient : MonoBehaviour
{
    [Tooltip("ws://localhost:8000/chat  or  wss://<host>/chat")]
    public string agentUrl = "ws://localhost:8000/chat";
    public MonoBehaviour viewerBehaviour;     // a MonoBehaviour implementing IMolViewer (optional, inspector)
    public IMolViewer viewer;                 // or assign in code
    public MonoBehaviour actionsBehaviour;    // a MonoBehaviour implementing IAgentActions (optional, inspector)
    public IAgentActions actions;             // or assign in code — lets the agent act in your app

    // Callbacks (subscribe what you need).
    public event Action<string> OnToken;        // streamed reply text chunk
    public event Action<string> OnTranscript;   // what STT heard (audio turns)
    public event Action<AudioClip> OnAudioClip; // a decoded TTS clip (WAV); play it
    public event Action OnDone;                  // turn finished
    public event Action<string> OnError;        // error message

    WebSocket _ws;

    public async Task Connect()
    {
        if (viewer == null && viewerBehaviour is IMolViewer mv) viewer = mv;
        if (actions == null && actionsBehaviour is IAgentActions ia) actions = ia;
        _ws = new WebSocket(agentUrl);
        _ws.OnOpen += () => Debug.Log("[agent] connected " + agentUrl);
        _ws.OnError += e => OnError?.Invoke(e);
        _ws.OnClose += c => Debug.Log("[agent] closed " + c);
        _ws.OnMessage += bytes => Handle(Encoding.UTF8.GetString(bytes));
        await _ws.Connect();
    }

    void Update()
    {
#if !UNITY_WEBGL || UNITY_EDITOR
        _ws?.DispatchMessageQueue();   // pump received messages on the main thread
#endif
    }

    public async void SendUserText(string text)
    {
        if (_ws == null || _ws.State != WebSocketState.Open) { OnError?.Invoke("not connected"); return; }
        await _ws.SendText(new JObject { ["type"] = "user_text", ["text"] = text }.ToString());
    }

    public async void SetVoice(string backend)  // "cloned" | "polly" | "auto"
        => await Send(new JObject { ["type"] = "set_voice", ["backend"] = backend });

    public async void Interrupt()                // barge-in: drop the running turn
        => await Send(new JObject { ["type"] = "interrupt" });

    async Task Send(JObject o)
    {
        if (_ws != null && _ws.State == WebSocketState.Open) await _ws.SendText(o.ToString());
    }

    void Handle(string json)
    {
        JObject ev;
        try { ev = JObject.Parse(json); } catch { return; }
        switch ((string)ev["type"])
        {
            case "token":      OnToken?.Invoke((string)ev["text"]); break;
            case "transcript": OnTranscript?.Invoke((string)ev["text"]); break;
            case "viewer":     DispatchViewer((string)ev["command"], (JObject)ev["args"] ?? new JObject()); break;
            case "app":        DispatchApp((string)ev["action"], (JObject)ev["args"] ?? new JObject(), (int?)ev["id"]); break;
            case "audio":      PlayAudio((string)ev["audio_b64"], (string)ev["mime"]); break;
            case "done":       OnDone?.Invoke(); break;
            case "error":      OnError?.Invoke((string)ev["message"]); break;
            case "voices":     Debug.Log("[agent] voices: " + ev["available"]); break;
            // tool / voice / interrupted: informational — ignore or surface as you like
        }
    }

    async void DispatchViewer(string command, JObject args)
    {
        bool ok = true; string err = null;
        try { viewer?.HandleViewerCommand(command, args); }
        catch (Exception e) { ok = false; err = e.Message; Debug.LogError("[agent] viewer " + command + ": " + e); }
        // Report render result back (telemetry / lets the agent know it failed).
        await Send(new JObject { ["type"] = "viewer_ack", ["command"] = command, ["ok"] = ok, ["error"] = err });
    }

    // The agent wants to act in your app (move/point/gesture its avatar, etc.).
    // ack = "accepted/started" (not "finished"), so a walk animation doesn't make
    // the agent wait; ok=false (no IAgentActions, or it returned false) tells the
    // agent honestly that the action wasn't supported.
    async void DispatchApp(string action, JObject args, int? id)
    {
        bool ok = false; string err = null;
        try { ok = actions != null && actions.HandleAgentAction(action, args); if (actions == null) err = "no IAgentActions handler"; }
        catch (Exception e) { err = e.Message; Debug.LogError("[agent] app " + action + ": " + e); }
        if (id.HasValue)
            await Send(new JObject { ["type"] = "app_ack", ["id"] = id.Value, ["action"] = action, ["ok"] = ok, ["error"] = err });
    }

    // --- audio: the cloned voice is 16-bit PCM WAV → AudioClip. (Polly is MP3;
    //     Unity can't decode MP3 from memory without a plugin — request the
    //     cloned/Auto voice, or add an MP3 decoder, if you need Polly audio.) ---
    void PlayAudio(string b64, string mime)
    {
        if (string.IsNullOrEmpty(b64)) return;
        var bytes = Convert.FromBase64String(b64);
        if (mime != null && mime.Contains("wav")) { var clip = WavToClip(bytes); if (clip) OnAudioClip?.Invoke(clip); }
        else Debug.LogWarning("[agent] non-WAV audio (" + mime + ") — add an MP3 decoder or use the cloned voice.");
    }

    static AudioClip WavToClip(byte[] wav)
    {
        if (wav.Length < 44) return null;                              // header
        int channels = BitConverter.ToInt16(wav, 22);
        int rate = BitConverter.ToInt32(wav, 24);
        // find the 'data' chunk
        int p = 12;
        while (p + 8 < wav.Length && !(wav[p] == 'd' && wav[p + 1] == 'a' && wav[p + 2] == 't' && wav[p + 3] == 'a'))
            p += 8 + BitConverter.ToInt32(wav, p + 4);
        int dataLen = BitConverter.ToInt32(wav, p + 4), data = p + 8;
        int n = dataLen / 2;
        var samples = new float[n];
        for (int i = 0; i < n; i++) samples[i] = BitConverter.ToInt16(wav, data + i * 2) / 32768f;
        var clip = AudioClip.Create("tts", n / Mathf.Max(1, channels), Mathf.Max(1, channels), rate, false);
        clip.SetData(samples, 0);
        return clip;
    }

    async void OnApplicationQuit() { if (_ws != null) await _ws.Close(); }
}
