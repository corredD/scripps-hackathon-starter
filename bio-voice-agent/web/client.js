// Web client for the decoupled agent API.
// Text in; streamed reply text + Polly audio out; and {type:"viewer"} commands
// forwarded to the Mol* side panel (viewer.js). This is one client of the agent
// protocol — a Unity/MR app would consume the same WebSocket events.

const log = document.getElementById("log");
const statusEl = document.getElementById("status");
const form = document.getElementById("f");
const qIn = document.getElementById("q");
const muteBtn = document.getElementById("muteBtn");
const micBtn = document.getElementById("micBtn");
const voiceSel = document.getElementById("voiceSel");
const VOICE_LABELS = {
  cloned: "Art Olson (cloned)",
  auto: "Auto (cloned → Polly)",
  polly: "Polly Ruth (neural)",
  "polly-matthew": "Polly Matthew (generative)",
  "polly-ruth-gen": "Polly Ruth (generative)",
};

let adaEl = null;

// Agent endpoint. For the bundled local server it's same-origin. When this page
// is hosted elsewhere (e.g. the lab-site playground), pass ?agent=wss://host or
// ?agent=wss://host/chat to point at the deployed agent — no rebuild needed.
const _agent = new URLSearchParams(location.search).get("agent");
const wsURL = _agent
  ? _agent.replace(/\/+$/, "") + (/\/chat$/.test(_agent) ? "" : "/chat")
  : (location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/chat";
let ws;

function connect() {
  ws = new WebSocket(wsURL);
  ws.onopen = () => (statusEl.textContent = "connected · " + wsURL);
  ws.onclose = () => { statusEl.textContent = "disconnected — retrying…"; setTimeout(connect, 1500); };
  ws.onerror = () => (statusEl.textContent = "connection error");
  ws.onmessage = (e) => handle(JSON.parse(e.data));
}

function addTurn(cls, text) {
  const d = document.createElement("div");
  d.className = "turn " + cls;
  d.textContent = text;
  log.appendChild(d);
  log.scrollTop = log.scrollHeight;
  return d;
}

function handle(ev) {
  if (ev.type === "token") {
    if (!adaEl) adaEl = addTurn("ada", "");
    adaEl.textContent += ev.text;
    log.scrollTop = log.scrollHeight;
  } else if (ev.type === "audio") {
    enqueueAudio(ev.audio_b64, ev.mime, ev.emph);
  } else if (ev.type === "voices") {
    // Populate the dropdown with the backends the server actually has.
    if (voiceSel) {
      voiceSel.innerHTML = "";
      (ev.available || []).forEach((name) => {
        const o = document.createElement("option");
        o.value = name; o.textContent = VOICE_LABELS[name] || name;
        voiceSel.appendChild(o);
      });
      if (ev.active) voiceSel.value = ev.active;
      if (!ev.available || !ev.available.length) {
        const o = document.createElement("option"); o.textContent = "(no voice)"; voiceSel.appendChild(o);
      }
    }
  } else if (ev.type === "voice") {
    if (voiceSel && ev.active) voiceSel.value = ev.active;   // server confirmed the switch
  } else if (ev.type === "transcript") {
    addTurn("you", ev.text ? "🎤 " + ev.text : "🎤 (didn't catch that)");
    adaEl = null;
  } else if (ev.type === "interrupted") {
    adaEl = null;   // server acked barge-in; old turn's events are now dropped
  } else if (ev.type === "viewer") {
    // Drive the local Mol* viewer; show a faint trace line in the chat.
    if (window.handleViewerCommand) window.handleViewerCommand(ev.command, ev.args || {}, ev.id);
    addTurn("viewer", `▸ ${ev.command}(${JSON.stringify(ev.args || {})})`);
    adaEl = null;
  } else if (ev.type === "app") {
    // The agent acted in its host app (avatar/scene). This web page has no
    // avatar, so just show the attempt — and ack ok immediately so the agent
    // (which blocks for an app_ack on /chat) isn't left waiting 8s.
    addTurn("viewer", `🎬 ${ev.action}(${JSON.stringify(ev.args || {})})`);
    if (ev.id != null && ws.readyState === WebSocket.OPEN)
      ws.send(JSON.stringify({ type: "app_ack", id: ev.id, action: ev.action, ok: true }));
    adaEl = null;
  } else if (ev.type === "tool") {
    addTurn("tool", `↳ looking up ${ev.name}`);
    adaEl = null;
  } else if (ev.type === "done") {
    adaEl = null;
  } else if (ev.type === "error") {
    addTurn("tool", "error: " + ev.message);
    adaEl = null;
  }
}

form.onsubmit = (e) => {
  e.preventDefault();
  const text = qIn.value.trim();
  if (!text || ws.readyState !== WebSocket.OPEN) return;
  // Barge-in: a new typed message interrupts whatever Art is currently saying —
  // stop local playback and tell the server to drop the in-flight turn (same as
  // pressing the mic). The new user_text then supersedes it.
  if (isSpeaking()) sendInterrupt();
  addTurn("you", text);
  adaEl = null;
  ws.send(JSON.stringify({ type: "user_text", text }));
  qIn.value = "";
};

// --- Voice playback (TTS streamed from the server, one clip per clause).
// Audio events arrive in order; we queue them so clips never overlap.
let audioOn = true;
const audioQueue = [];
let audioPlaying = false;
let currentAudio = null;   // the <audio> currently playing (for barge-in)

function enqueueAudio(b64, mime, emph) {
  if (!audioOn) return;
  const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
  // emph (when present) is the glow change that goes with THIS clip — applied
  // at playback start so the emphasis tracks the spoken words. undefined = no
  // change; null = clear the glow; object = a selection to emphasize.
  audioQueue.push({ url: URL.createObjectURL(new Blob([bytes], { type: mime || "audio/mpeg" })), emph });
  if (!audioPlaying) playNext();
}

function playNext() {
  const item = audioQueue.shift();
  if (!item) { audioPlaying = false; currentAudio = null; return; }
  const url = item.url;
  audioPlaying = true;
  if (item.emph !== undefined && window.handleViewerCommand) {
    window.handleViewerCommand("emphasize", item.emph === null ? { clear: true } : { selection: item.emph });
  }
  const a = new Audio(url);
  currentAudio = a;
  const next = () => { URL.revokeObjectURL(url); playNext(); };
  a.onended = next;
  a.onerror = next;
  a.play().catch(next);   // autoplay needs a prior gesture; Send counts
}

// Barge-in: stop Ada immediately — drop queued clips and halt the current one.
function isSpeaking() { return audioPlaying || audioQueue.length > 0; }
function stopAudioPlayback() {
  audioQueue.length = 0;
  if (currentAudio) { try { currentAudio.pause(); } catch (e) {} currentAudio = null; }
  audioPlaying = false;
}
function sendInterrupt() {
  stopAudioPlayback();
  if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: "interrupt" }));
}

if (muteBtn) {
  muteBtn.onclick = () => {
    audioOn = !audioOn;
    muteBtn.textContent = audioOn ? "🔊" : "🔇";
    if (!audioOn) { audioQueue.length = 0; }
  };
}

// --- Push-to-talk: hold 🎤 (or spacebar) to record, release to send.
// Browser audio (webm/opus or mp4) goes to the server, which transcribes it
// with Amazon Transcribe and runs it as a normal turn.
let mediaStream = null, recorder = null, chunks = [], recording = false;

async function ensureMic() {
  if (mediaStream) return mediaStream;
  mediaStream = await navigator.mediaDevices.getUserMedia({
    audio: { echoCancellation: true, noiseSuppression: true, channelCount: 1 },
  });
  return mediaStream;
}

async function startRec() {
  if (recording || !ws || ws.readyState !== WebSocket.OPEN) return;
  if (isSpeaking()) sendInterrupt();   // pressing the mic while Ada talks = barge-in
  try { await ensureMic(); }
  catch (e) { statusEl.textContent = "mic blocked: " + e.message; return; }
  chunks = [];
  const mt = MediaRecorder.isTypeSupported("audio/webm;codecs=opus") ? "audio/webm;codecs=opus" : "";
  recorder = new MediaRecorder(mediaStream, mt ? { mimeType: mt } : undefined);
  recorder.ondataavailable = (e) => { if (e.data && e.data.size) chunks.push(e.data); };
  recorder.onstop = sendRec;
  recorder.start();
  recording = true;
  if (micBtn) { micBtn.classList.add("rec"); micBtn.textContent = "● listening"; }
}

function stopRec() {
  if (!recording) return;
  recording = false;
  if (micBtn) { micBtn.classList.remove("rec"); micBtn.textContent = "🎤"; }
  try { recorder.stop(); } catch (e) { /* ignore */ }
}

function sendAudioBuffer(uint8, mime) {
  if (!uint8.length || ws.readyState !== WebSocket.OPEN) return;
  let bin = "";
  for (let i = 0; i < uint8.length; i++) bin += String.fromCharCode(uint8[i]);
  ws.send(JSON.stringify({ type: "user_audio", audio_b64: btoa(bin), mime }));
}

async function sendRec() {
  const blob = new Blob(chunks, { type: (recorder && recorder.mimeType) || "audio/webm" });
  if (!blob.size) return;
  sendAudioBuffer(new Uint8Array(await blob.arrayBuffer()), blob.type);
}

// Report each viewer command's render result back to the agent (ack/error) and
// surface failures in the chat — so a bad command isn't silently dropped.
window.onViewerResult = (command, ok, error, id) => {
  if (!ok) addTurn("tool", `viewer ${command} failed: ${error || "error"}`);
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ type: "viewer_ack", id, command, ok, error: error || null }));
  }
};

if (voiceSel) {
  voiceSel.onchange = () => {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: "set_voice", backend: voiceSel.value }));
    }
  };
}

if (micBtn) {
  micBtn.addEventListener("mousedown", startRec);
  micBtn.addEventListener("mouseup", stopRec);
  micBtn.addEventListener("mouseleave", stopRec);
  micBtn.addEventListener("touchstart", (e) => { e.preventDefault(); startRec(); });
  micBtn.addEventListener("touchend", (e) => { e.preventDefault(); stopRec(); });
}
// Spacebar push-to-talk, but only when not typing in the text box.
window.addEventListener("keydown", (e) => {
  if (e.code === "Space" && document.activeElement !== qIn && !recording && !e.repeat) {
    e.preventDefault(); startRec();
  }
});
window.addEventListener("keyup", (e) => {
  if (e.code === "Space" && recording) { e.preventDefault(); stopRec(); }
});

// --- Hands-free voice (opt-in): Silero VAD auto-sends utterances and lets you
// interrupt Ada by just talking (barge-in). Uses @ricky0123/vad-web from CDN.
// Echo note: with laptop speakers Ada's own voice can re-trigger the mic — use
// headphones for the best result; minSpeechFrames debounces short blips.
let micVad = null, handsFree = false;
const hfBtn = document.getElementById("hfBtn");

async function initVad() {
  if (micVad) return micVad;
  if (typeof vad === "undefined") { statusEl.textContent = "VAD library not loaded"; return null; }
  micVad = await vad.MicVAD.new({
    // CDN asset paths — if the console shows 404s for the model/wasm, these are
    // the knobs to adjust (the usual vad-web gotcha).
    baseAssetPath: "https://cdn.jsdelivr.net/npm/@ricky0123/vad-web@0.0.22/dist/",
    onnxWASMBasePath: "https://cdn.jsdelivr.net/npm/onnxruntime-web@1.18.0/dist/",
    minSpeechFrames: 5,
    redemptionFrames: 12,
    onSpeechStart: () => { if (isSpeaking()) sendInterrupt(); },     // barge-in
    onSpeechEnd: (audio) => sendAudioBuffer(new Uint8Array(vad.utils.encodeWAV(audio)), "audio/wav"),
  });
  return micVad;
}

async function toggleHandsFree() {
  if (!handsFree) {
    statusEl.textContent = "starting hands-free…";
    let v;
    try { v = await initVad(); } catch (e) { statusEl.textContent = "VAD error: " + e.message; return; }
    if (!v) return;
    v.start(); handsFree = true;
    if (hfBtn) { hfBtn.classList.add("rec"); hfBtn.textContent = "🎧 on"; }
    statusEl.textContent = "hands-free on — just talk (headphones recommended)";
  } else {
    if (micVad) micVad.pause();
    handsFree = false;
    if (hfBtn) { hfBtn.classList.remove("rec"); hfBtn.textContent = "🎧"; }
    statusEl.textContent = "hands-free off";
  }
}
if (hfBtn) hfBtn.onclick = toggleHandsFree;

connect();
