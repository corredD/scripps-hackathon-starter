// Unity client for the Amazon Nova 2 Sonic speech-to-speech backend (/sonic).
//
// This is the audio sibling of AgentClient.cs (which speaks /chat). It mirrors
// web/sonic_client.js byte-for-byte on the wire — that contract is already
// verified against the live model, so the risk here is confined to Unity glue
// (mic sample rate, the playback ring buffer), NOT the protocol.
//
//   push-to-talk mic ──16k mono int16 PCM (b64)──► /sonic ──► Nova 2 Sonic
//   ◄── transcript / reply text · 24k PCM audio · viewer commands · tool log ──
//
// Reuses IMolViewer from AgentClient.cs. Render viewer commands on your own 3D
// viewer (map per ../../web/VIEWER_PROTOCOL.md).
//
// === UNITY-UNTESTED ===
// The /sonic protocol is server-verified; this C# has not been compiled in
// Unity. Expect to nudge the mic-rate handling and ring-buffer sizing on device.
//
// Deps (Package Manager): NativeWebSocket, com.unity.nuget.newtonsoft-json.

using System;
using System.Text;
using System.Threading.Tasks;
using NativeWebSocket;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using UnityEngine;

[RequireComponent(typeof(AudioSource))]
public class NovaSonicClient : MonoBehaviour
{
    [Tooltip("ws://localhost:8000/sonic  or  ws://<host-ip>:8000/sonic")]
    public string sonicUrl = "ws://localhost:8000/sonic";

    [Tooltip("A MonoBehaviour implementing IMolViewer (optional; assign in code instead).")]
    public MonoBehaviour viewerBehaviour;
    public IMolViewer viewer;

    [Tooltip("A MonoBehaviour implementing IAgentActions — lets the agent act in your app (move/point/gesture its avatar). Optional.")]
    public MonoBehaviour actionsBehaviour;
    public IAgentActions actions;   // IAgentActions is defined in AgentClient.cs

    [Tooltip("Auto-reconnect when the stream drops (Nova caps a session at ~8 min).")]
    public bool autoReconnect = true;

    public event Action OnReady;                  // session up — push-to-talk available
    public event Action<string> OnTranscript;     // what the model heard (USER ASR)
    public event Action<string> OnToken;          // assistant reply text (display it)
    public event Action<string, JObject> OnTool;  // a tool-call record (name, full record)
    public event Action<string> OnError;

    const int InputRate = 16000;    // we send 16k mono 16-bit PCM (must match /sonic)
    const int OutputRate = 24000;   // Nova returns 24k mono 16-bit PCM

    WebSocket _ws;
    bool _ready;
    bool _closing;

    // ---- audio OUT: ONE streaming AudioClip fed from a thread-safe ring buffer.
    // (A response is ~80 PCM chunks; per-chunk clips drift/click and are hard to
    // interrupt. The ring lets OnAudioRead pull smoothly and makes barge-in a
    // single buffer flush.)
    AudioSource _audio;
    readonly object _ringLock = new object();
    float[] _ring;
    int _ringRead, _ringWrite, _ringCount;

    // ---- mic IN (push-to-talk) ----
    AudioClip _micClip;
    string _micDevice;
    int _micRate;       // ACTUAL device rate — often 44.1k/48k, NOT 16k.
    int _micReadPos;
    bool _talking;

    async void Start()
    {
        if (viewer == null && viewerBehaviour is IMolViewer v) viewer = v;
        if (actions == null && actionsBehaviour is IAgentActions ia) actions = ia;
        _audio = GetComponent<AudioSource>();
        _ring = new float[OutputRate * 30];   // 30 s headroom

        // Mic permission (Quest/Android requires a runtime grant + manifest entry,
        // else capture silently returns nothing).
        if (!Application.HasUserAuthorization(UserAuthorization.Microphone))
            await Application.RequestUserAuthorization(UserAuthorization.Microphone);

        SetupOutputClip();
        await Connect();
    }

    void SetupOutputClip()
    {
        // stream:true -> Unity calls OnAudioRead on the audio thread for samples.
        // Clip frequency = 24000 so Unity resamples 24k -> device rate for us.
        var clip = AudioClip.Create("nova_out", OutputRate, 1, OutputRate, true, OnAudioRead);
        _audio.clip = clip;
        _audio.loop = true;
        _audio.Play();
    }

    // audio-thread callback: drain the ring; silence when empty.
    void OnAudioRead(float[] data)
    {
        lock (_ringLock)
        {
            for (int i = 0; i < data.Length; i++)
            {
                if (_ringCount > 0) { data[i] = _ring[_ringRead]; _ringRead = (_ringRead + 1) % _ring.Length; _ringCount--; }
                else data[i] = 0f;
            }
        }
    }

    void EnqueueOut(float[] s)
    {
        lock (_ringLock)
        {
            for (int i = 0; i < s.Length; i++)
            {
                _ring[_ringWrite] = s[i];
                _ringWrite = (_ringWrite + 1) % _ring.Length;
                if (_ringCount < _ring.Length) _ringCount++;
                else _ringRead = (_ringRead + 1) % _ring.Length;  // overwrite oldest
            }
        }
    }

    /// Barge-in: drop any queued/playing audio (e.g. when the user starts talking).
    public void FlushPlayback() { lock (_ringLock) { _ringRead = _ringWrite; _ringCount = 0; } }

    // ---- connection ----
    public async Task Connect()
    {
        _ws = new WebSocket(sonicUrl);
        _ws.OnOpen += () => Debug.Log("[sonic] connected");
        _ws.OnError += (e) => OnError?.Invoke(e);
        _ws.OnClose += (e) => { _ready = false; if (autoReconnect && !_closing) _ = Reconnect(); };
        _ws.OnMessage += OnMessage;
        await _ws.Connect();
    }

    async Task Reconnect()
    {
        // Nova caps a connection at ~8 min. A fresh WS = a fresh Nova session
        // (server creates one per connection), so conversation context resets;
        // full continuation needs the documented server-side reconnect pattern.
        await Task.Delay(500);
        if (_closing) return;
        try { await Connect(); } catch (Exception e) { OnError?.Invoke("reconnect failed: " + e.Message); }
    }

    void OnMessage(byte[] bytes)
    {
        JObject msg;
        try { msg = JObject.Parse(Encoding.UTF8.GetString(bytes)); }
        catch { return; }
        switch ((string)msg["type"])
        {
            case "ready": _ready = true; OnReady?.Invoke(); break;
            case "transcript": OnTranscript?.Invoke((string)msg["text"]); break;
            case "token": OnToken?.Invoke((string)msg["text"]); break;
            case "audio": EnqueueOut(DecodePcm16((string)msg["audio_b64"])); break;
            case "viewer":
                viewer?.HandleViewerCommand((string)msg["command"], msg["args"] as JObject ?? new JObject());
                break;
            case "app":   // agent acts in your app (avatar/scene); fire-and-forget on /sonic
                actions?.HandleAgentAction((string)msg["action"], msg["args"] as JObject ?? new JObject());
                break;
            case "tool": OnTool?.Invoke((string)msg["tool"], msg); break;
            case "error": OnError?.Invoke((string)msg["message"]); break;
        }
    }

    static float[] DecodePcm16(string b64)
    {
        var pcm = Convert.FromBase64String(b64);
        int n = pcm.Length / 2;
        var f = new float[n];
        for (int i = 0; i < n; i++)
        {
            short s = (short)(pcm[i * 2] | (pcm[i * 2 + 1] << 8));   // little-endian
            f[i] = s / 32768f;
        }
        return f;
    }

    void Update()
    {
#if !UNITY_WEBGL || UNITY_EDITOR
        _ws?.DispatchMessageQueue();   // deliver WS callbacks on the main thread
#endif
        if (_talking) PumpMic();
    }

    // ---- push-to-talk: call StartTalk() on press, StopTalk() on release ----
    public async void StartTalk()
    {
        if (!_ready || _talking) return;
        FlushPlayback();   // barge-in over any current reply
        _micDevice = Microphone.devices.Length > 0 ? Microphone.devices[0] : null;
        _micClip = Microphone.Start(_micDevice, true, 10, InputRate);
        _micRate = _micClip.frequency;   // Unity may IGNORE 16k and use the device rate
        _micReadPos = 0;
        _talking = true;
        await Send(new { type = "audio_start" });
    }

    public async void StopTalk()
    {
        if (!_talking) return;
        _talking = false;
        Microphone.End(_micDevice);
        await Send(new { type = "audio_end" });
    }

    void PumpMic()
    {
        int pos = Microphone.GetPosition(_micDevice);
        int avail = pos - _micReadPos;
        if (avail < 0) avail += _micClip.samples;   // wrapped
        if (avail < 1600) return;                    // ~100 ms at 16k before sending

        var buf = new float[avail];
        _micClip.GetData(buf, _micReadPos);          // reads circularly from offset
        _micReadPos = (_micReadPos + avail) % _micClip.samples;

        var pcm = FloatToPcm16(_micRate == InputRate ? buf : Resample(buf, _micRate, InputRate));
        _ = Send(new { type = "audio", pcm_b64 = Convert.ToBase64String(pcm) });
    }

    static float[] Resample(float[] input, int inRate, int outRate)
    {
        if (inRate == outRate) return input;
        double ratio = (double)inRate / outRate;
        int outLen = (int)(input.Length / ratio);
        var outBuf = new float[outLen];
        for (int i = 0; i < outLen; i++) outBuf[i] = input[(int)(i * ratio)];   // nearest-sample
        return outBuf;
    }

    static byte[] FloatToPcm16(float[] f)
    {
        var b = new byte[f.Length * 2];
        for (int i = 0; i < f.Length; i++)
        {
            float c = Mathf.Clamp(f[i], -1f, 1f);
            short s = (short)(c < 0 ? c * 32768 : c * 32767);
            b[i * 2] = (byte)(s & 0xff);
            b[i * 2 + 1] = (byte)((s >> 8) & 0xff);
        }
        return b;
    }

    /// Inject context the model should know (NOT a spoken turn — Nova only
    /// generates from audio; typed text is context only).
    public async void SendContext(string text) { if (_ready) await Send(new { type = "user_text", text }); }

    Task Send(object o)
    {
        if (_ws == null || _ws.State != WebSocketState.Open) return Task.CompletedTask;
        return _ws.SendText(JsonConvert.SerializeObject(o));
    }

    async void OnApplicationQuit()
    {
        _closing = true;
        if (_talking) Microphone.End(_micDevice);
        if (_ws != null) await _ws.Close();
    }
}
