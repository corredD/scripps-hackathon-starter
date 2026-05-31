// Minimal test client for the Nova 2 Sonic speech-to-speech backend (/sonic).
//
// Push-to-talk: capture mic -> downsample to 16 kHz mono 16-bit PCM -> stream as
// base64 chunks. The model returns 24 kHz PCM audio (played here) + transcript /
// reply text, and drives the Mol* viewer via the shared VIEWER PROTOCOL
// (handleViewerCommand in viewer.js). Tool-call requests are logged.
//
// Override the endpoint with ?agent=ws://host:port/sonic if not same-origin.

const params = new URLSearchParams(location.search);
const WS_URL = params.get("agent") ||
  ((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/sonic");

const logEl = document.getElementById("log");
const statusEl = document.getElementById("status");
const micBtn = document.getElementById("micBtn");
const muteBtn = document.getElementById("muteBtn");
let muted = false;

function add(cls, text) {
  const d = document.createElement("div");
  d.className = "turn " + cls;
  d.textContent = text;
  logEl.appendChild(d);
  logEl.scrollTop = logEl.scrollHeight;
  return d;
}
const setStatus = (s) => { statusEl.textContent = s; };

// --- viewer hook: /sonic is fire-and-forget, so just log render results ------
window.onViewerResult = (command, ok, error) => {
  if (!ok) add("err", `viewer could not apply ${command}: ${error}`);
};

// --- WebSocket ---------------------------------------------------------------
let ws = null;
let asstLine = null;   // current assistant text line (accumulates tokens)

function connect() {
  ws = new WebSocket(WS_URL);
  ws.onopen = () => setStatus("connected — starting Nova Sonic session…");
  ws.onclose = () => setStatus("disconnected");
  ws.onerror = () => setStatus("connection error");
  ws.onmessage = (e) => {
    const m = JSON.parse(e.data);
    switch (m.type) {
      case "ready": setStatus("ready — hold 🎤 (or spacebar) and speak"); break;
      case "transcript": add("you", "🗣 " + m.text); asstLine = null; break;
      case "token":
        if (!asstLine) asstLine = add("asst", "");
        asstLine.textContent += m.text;
        break;
      case "audio": if (!muted) playPcm(m.audio_b64, m.sampleRate || 24000); break;
      case "viewer":
        add("viewer", `▸ ${m.command} ${JSON.stringify(m.args)}`);
        if (window.handleViewerCommand) window.handleViewerCommand(m.command, m.args || {});
        break;
      case "app":
        // Agent acted in its host app (avatar/scene). /sonic is fire-and-forget;
        // this web page has no avatar, so just log the attempt.
        add("viewer", `🎬 ${m.action} ${JSON.stringify(m.args)}`);
        break;
      case "tool":
        add("tool", `🔧 ${m.tool} ${JSON.stringify(m.input || {})} → ${m.status}${m.detail ? " (" + m.detail + ")" : ""}`);
        break;
      case "error": add("err", "⚠ " + m.message); break;
    }
  };
}
connect();

// --- audio OUT: play 24 kHz mono 16-bit PCM, queued back-to-back --------------
let outCtx = null, nextTime = 0;
function playPcm(b64, sampleRate) {
  if (!outCtx) outCtx = new (window.AudioContext || window.webkitAudioContext)();
  const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
  const samples = new Int16Array(bytes.buffer);
  const buf = outCtx.createBuffer(1, samples.length, sampleRate);
  const ch = buf.getChannelData(0);
  for (let i = 0; i < samples.length; i++) ch[i] = samples[i] / 32768;
  const src = outCtx.createBufferSource();
  src.buffer = buf;
  src.connect(outCtx.destination);
  const now = outCtx.currentTime;
  if (nextTime < now) nextTime = now;
  src.start(nextTime);
  nextTime += buf.duration;
}

// --- audio IN: push-to-talk, downsample to 16 kHz mono 16-bit PCM ------------
let micStream = null, inCtx = null, procNode = null, recording = false;

function floatTo16kPcmB64(input, inRate) {
  const ratio = inRate / 16000;
  const outLen = Math.floor(input.length / ratio);
  const out = new Int16Array(outLen);
  for (let i = 0; i < outLen; i++) {
    const s = Math.max(-1, Math.min(1, input[Math.floor(i * ratio)]));
    out[i] = s < 0 ? s * 32768 : s * 32767;
  }
  let bin = "";
  const u8 = new Uint8Array(out.buffer);
  for (let i = 0; i < u8.length; i++) bin += String.fromCharCode(u8[i]);
  return btoa(bin);
}

async function startRecording() {
  if (recording || !ws || ws.readyState !== 1) return;
  recording = true;
  micBtn.classList.add("rec");
  micBtn.textContent = "● recording…";
  if (outCtx && outCtx.state === "suspended") outCtx.resume();
  if (!micStream) {
    micStream = await navigator.mediaDevices.getUserMedia(
      { audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true } });
  }
  inCtx = new (window.AudioContext || window.webkitAudioContext)();
  const source = inCtx.createMediaStreamSource(micStream);
  procNode = inCtx.createScriptProcessor(4096, 1, 1);
  ws.send(JSON.stringify({ type: "audio_start" }));
  procNode.onaudioprocess = (ev) => {
    if (!recording) return;
    const pcm = floatTo16kPcmB64(ev.inputBuffer.getChannelData(0), inCtx.sampleRate);
    ws.send(JSON.stringify({ type: "audio", pcm_b64: pcm }));
  };
  source.connect(procNode);
  procNode.connect(inCtx.destination);
}

function stopRecording() {
  if (!recording) return;
  recording = false;
  micBtn.classList.remove("rec");
  micBtn.textContent = "🎤 hold to talk";
  try { ws.send(JSON.stringify({ type: "audio_end" })); } catch (e) { /* ignore */ }
  if (procNode) { procNode.disconnect(); procNode.onaudioprocess = null; procNode = null; }
  if (inCtx) { inCtx.close(); inCtx = null; }
}

micBtn.addEventListener("mousedown", startRecording);
micBtn.addEventListener("mouseup", stopRecording);
micBtn.addEventListener("mouseleave", stopRecording);
micBtn.addEventListener("touchstart", (e) => { e.preventDefault(); startRecording(); });
micBtn.addEventListener("touchend", (e) => { e.preventDefault(); stopRecording(); });
window.addEventListener("keydown", (e) => {
  if (e.code === "Space" && e.target.tagName !== "INPUT" && !e.repeat) { e.preventDefault(); startRecording(); }
});
window.addEventListener("keyup", (e) => {
  if (e.code === "Space" && e.target.tagName !== "INPUT") { e.preventDefault(); stopRecording(); }
});

muteBtn.addEventListener("click", () => {
  muted = !muted;
  muteBtn.textContent = muted ? "🔇" : "🔊";
});

// Typed text = context injection only (no spoken reply from the model).
document.getElementById("f").addEventListener("submit", (e) => {
  e.preventDefault();
  const q = document.getElementById("q");
  const text = q.value.trim();
  if (text && ws && ws.readyState === 1) {
    ws.send(JSON.stringify({ type: "user_text", text }));
    add("you", "(context) " + text);
    q.value = "";
  }
});
