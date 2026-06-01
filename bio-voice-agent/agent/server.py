"""WebSocket + HTTP API for the structural-biology agent.

This is the **decoupled agent service**: any client (the bundled web test page,
a Unity/MR app, a Python script) opens a WebSocket and exchanges JSON. The brain
is a Strands agent on Bedrock/Claude (see agent_core.py). The agent answers AND
drives a molecular viewer by emitting viewer commands the client renders on its
own viewer — see web/VIEWER_PROTOCOL.md.

Run locally (text in, voice out; no GPU):
    AWS_PROFILE=<profile> AWS_REGION=us-west-2 \
        uv run --with 'boto3,fastapi,uvicorn,websockets,strands-agents' \
        bio-voice-agent/agent/server.py

WebSocket /chat — client -> server, one JSON object per message:
    {"type": "user_text",  "text": "..."}                   ("text" also accepted)
    {"type": "user_audio", "audio_b64": "...", "mime": "..."}  # push-to-talk; Transcribe STT
    {"type": "interrupt"}                                   # barge-in: drop the running turn
Server -> client events (streamed, in order):
    {"type": "transcript",  "text": "..."}                  # what STT heard (audio turns)
    {"type": "token",   "text": "..."}                      # spoken reply, streamed
    {"type": "viewer",  "command": "...", "args": {...}}    # viewer protocol
    {"type": "audio",   "audio_b64": "...", "mime": "audio/mpeg"}  # TTS clip, per clause
    {"type": "tool",    "name": "..."}                      # a data lookup ran (UI hint)
    {"type": "interrupted"}                                 # ack of a barge-in
    {"type": "done"}
    {"type": "error",   "message": "..."}

New input supersedes a running turn (barge-in). Each turn is tagged with an id;
events from a superseded turn are dropped, so the still-running agent thread of
an interrupted turn never leaks into the next one.

HTTP:
    GET  /health      -> {"status": "ok"}
    GET  /            -> the bundled web client (../web/index.html)
    POST /agent/once  -> {"text": "...", "viewer_commands": [...]}  # non-streaming one-shot

Voice: as the agent streams text we synthesize each clause with the configured
TTS backend (Polly by default) and push an `audio` event. Set TTS_ENABLED=0 to
disable. The agent runs on a worker thread and events arrive via a queue, so a
slow tool call never blocks the event loop or freezes the socket.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextvars
import itertools
import json
import os
import random
import re
import threading
from pathlib import Path

from fastapi import Body, FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from agent_core import DEFAULT_MODEL, build_agent
from system_prompt import EMPH_MARKUP_PROMPT

PROFILE = os.environ.get("AWS_PROFILE")
REGION = os.environ.get("AWS_REGION", "us-west-2")
MODEL_ID = os.environ.get("BEDROCK_MODEL_ID")
TTS_ENABLED = os.environ.get("TTS_ENABLED", "1") != "0"
FILLER_ENABLED = os.environ.get("FILLER_ENABLED", "1") != "0"
WEB_DIR = Path(__file__).resolve().parent.parent / "web"

# Spoken the instant a turn starts, so first-audio isn't gated on the agent's
# tool orchestration (loading/orienting a structure can take several seconds).
_FILLERS = ["Let me take a look.", "Sure, pulling that up.",
            "Okay, one moment.", "Let me bring that up."]

# Flush a chunk to TTS once it ends in sentence punctuation or a newline, so the
# client starts speaking before the whole reply has arrived. A period between
# digits (e.g. an IC50 of 3.14 nM) is not treated as a sentence end.
_SENTENCE = re.compile(r"(.+?(?:[!?…\n]|(?<!\d)\.(?!\d)))(\s+|$)", re.S)
# For the *first* clip of a turn we also break on a clause boundary (comma /
# semicolon / colon / dash) once there are a few words, so the agent starts
# speaking sooner — this is the main time-to-first-audio win. The rest of the
# turn uses _SENTENCE for natural prosody.
_CLAUSE = re.compile(r"(.{12,}?(?:[!?…\n,;:—–]|(?<!\d)\.(?!\d)))(\s+|$)", re.S)

# --- Inline emphasis markup ------------------------------------------------
# On /chat the agent points WHILE it talks by wrapping a phrase in
# [emph:SELECTOR] ... [/emph]. We strip the tags from the spoken/displayed text
# and turn each opening tag into an "emphasize" viewer command that the client
# fires when the matching audio clip starts playing — so the glow tracks the
# voice. (NOTE: the tag's colon would otherwise fool _CLAUSE, so we strip BEFORE
# clause-splitting and remember each tag's character position to time it.)
_EMPH_OPEN = re.compile(r"\[emph:([^\]]*)\]", re.I)
_EMPH_CLOSE = re.compile(r"\[/emph\]", re.I)
_EMPH_KEYWORDS = {"all", "polymer", "protein", "nucleic", "branched",
                  "ligand", "ion", "water", "coarse"}
_UNSET = object()   # speak(emph=_UNSET) -> no glow change for this clip


def _parse_emph_sel(inner: str):
    """[emph:SEL] inner -> a VIEWER PROTOCOL selection (keyword str or dict), or
    None for an unparseable/empty selector (treated as a clear)."""
    s = (inner or "").strip().strip("{}\"' ")
    if not s:
        return None
    if "=" in s:
        k, _, v = s.partition("=")
        k, v = k.strip().lower(), v.strip().strip("\"'")
        if not v:
            return None
        if k == "chain":
            return {"chain": v}
        if k in ("ligand", "lig"):
            return {"ligand": v}
        if k == "atom":
            return {"atom": v.upper()}
        if k in ("resi", "residue", "res", "seq"):
            try:
                if "-" in v:
                    a, _, b = v.partition("-")
                    return {"resi_range": [int(a), int(b)]}
                return {"auth_seq_id": int(v)}
            except ValueError:
                return None
        return None
    low = s.lower()
    return low if low in _EMPH_KEYWORDS else None


def _could_be_tag(rest: str) -> bool:
    """True if `rest` (starting at a '[') might still grow into an emph tag, so we
    should hold it back rather than emit a partial tag as literal text."""
    r = rest.lower()
    return "[emph:".startswith(r) or r.startswith("[emph:") or "[/emph]".startswith(r)


def _emph_scan(s: str):
    """Split a text stream into ordered items, deferring a trailing partial tag.

    Returns (items, held) where items is a list of ("text", str) | ("open", sel)
    | ("close",), and `held` is an unfinished tag prefix to prepend next time.
    """
    items: list = []
    i, n = 0, len(s)
    while i < n:
        j = s.find("[", i)
        if j == -1:
            items.append(("text", s[i:]))
            return items, ""
        if j > i:
            items.append(("text", s[i:j]))
        m = _EMPH_OPEN.match(s, j) or _EMPH_CLOSE.match(s, j)
        if m:
            items.append(("open", _parse_emph_sel(m.group(1)))
                         if m.re is _EMPH_OPEN else ("close",))
            i = m.end()
            continue
        rest = s[j:]
        if "]" not in rest and _could_be_tag(rest):
            return items, rest            # incomplete tag still streaming — hold it
        items.append(("text", "["))       # a bare '[' that isn't our markup
        i = j + 1
    return items, ""

# Each turn gets a monotonic id. The agent's callbacks read it via this
# contextvar; because asyncio.to_thread copies the context into the worker
# thread, an interrupted turn's orphaned thread keeps tagging its (now stale)
# events with the OLD id, so the drainer/clients can drop them. This is how
# barge-in works without trying to kill a thread (you can't).
_turn_var: contextvars.ContextVar[int] = contextvars.ContextVar("turn_id", default=0)

app = FastAPI(title="bio-voice-agent")


def _model_id() -> str:
    return MODEL_ID or DEFAULT_MODEL


@app.get("/health")
def health():
    return JSONResponse({"status": "ok", "model": _model_id(), "region": REGION})


@app.get("/")
def index():
    idx = WEB_DIR / "index.html"
    return FileResponse(idx) if idx.exists() else JSONResponse({"status": "ok"})


@app.get("/sonic-ui")
def sonic_ui():
    """The Nova 2 Sonic speech-to-speech test page (push-to-talk + Mol*)."""
    page = WEB_DIR / "sonic.html"
    return FileResponse(page) if page.exists() else JSONResponse({"status": "ok"})


@app.websocket("/chat")
async def chat(ws: WebSocket):
    await ws.accept()
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()  # all outbound events, tagged by turn id
    seen_tools: dict[str, str] = {}          # toolUseId -> name (emit UI hint once)
    state = {"turn": 0}                       # current (latest) turn id
    send_lock = asyncio.Lock()                # serialize all ws sends (one socket)
    # Pending viewer commands awaiting the client's render ack (id -> {event,result}).
    ack_lock = threading.Lock()
    ack_pending: dict[int, dict] = {}
    ack_ids = itertools.count(1)

    async def send(obj: dict) -> None:
        async with send_lock:
            await ws.send_json(obj)

    # Agent callbacks run on the worker thread and tag each event with the turn
    # id from the copied context (_turn_var). Events for a superseded turn are
    # dropped by the drainer, so an interrupted turn's still-running thread can't
    # leak into the next turn.
    #
    # emit_viewer is called from the agent's worker thread; it sends the command
    # to the client and BLOCKS for the client's render ack (id-correlated, short
    # timeout) so the tool returns the *real* outcome — the agent must not assume
    # a command rendered. Returns a message describing ok / failure / no-confirm.
    def emit_viewer(command: str, args: dict) -> str:
        cmd_id = next(ack_ids)
        ev = threading.Event()
        with ack_lock:
            ack_pending[cmd_id] = {"event": ev, "result": None}
        loop.call_soon_threadsafe(queue.put_nowait, ("viewer", _turn_var.get(), command, args, cmd_id))
        ev.wait(timeout=8.0)
        with ack_lock:
            result = ack_pending.pop(cmd_id, {}).get("result")
        if result is None:
            return f"Sent '{command}' to the viewer but received no confirmation; you cannot be sure it rendered."
        if result.get("ok"):
            return f"The viewer applied '{command}'."
        return (f"The viewer FAILED to apply '{command}': {result.get('error')}. "
                "Tell the user it did not work — do not claim it succeeded.")

    # emit_app drives the host app's avatar / scene (the APP PROTOCOL). Same
    # id-correlated ack round-trip as emit_viewer — kept separate so the proven
    # viewer path is untouched — but the ack means "accepted/started", not
    # "finished" (a walk animation shouldn't hold the wait). Apps that can't act
    # (e.g. the web page has no avatar) ack ok immediately so the agent isn't stalled.
    def emit_app(action: str, args: dict) -> str:
        cmd_id = next(ack_ids)
        ev = threading.Event()
        with ack_lock:
            ack_pending[cmd_id] = {"event": ev, "result": None}
        loop.call_soon_threadsafe(queue.put_nowait, ("app", _turn_var.get(), action, args, cmd_id))
        ev.wait(timeout=8.0)
        with ack_lock:
            result = ack_pending.pop(cmd_id, {}).get("result")
        if result is None:
            return f"Sent '{action}' to the app but received no confirmation; you cannot be sure it happened."
        if result.get("ok"):
            return f"The app accepted '{action}'."
        return (f"The app could NOT do '{action}': {result.get('error')}. "
                "Tell the user it didn't work — do not claim it succeeded.")

    def on_event(**kw) -> None:
        tid = _turn_var.get()
        data = kw.get("data")
        if data:
            loop.call_soon_threadsafe(queue.put_nowait, ("token", tid, data))
        ct = kw.get("current_tool_use") or {}
        tuid, name = ct.get("toolUseId"), ct.get("name")
        if tuid and name and tuid not in seen_tools:
            seen_tools[tuid] = name
            # viewer_* surface as 'viewer' events; avatar_*/app_* as 'app' events.
            if not name.startswith(("viewer_", "avatar_", "app_")):
                loop.call_soon_threadsafe(queue.put_nowait, ("tool", tid, name))

    history: list = []   # committed conversation; each turn runs a fresh agent
    try:
        build_agent(emit_viewer, on_event, emit_app=emit_app, profile=PROFILE,
                    region=REGION, model_id=_model_id(),
                    system_suffix=EMPH_MARKUP_PROMPT)  # validate creds/config early
    except Exception as exc:  # noqa: BLE001
        await send({"type": "error", "message": f"agent init failed: {exc!r}"})
        await ws.close()
        return

    # Optional: connect an MCP server (e.g. blender-mcp) so the agent can drive
    # other software directly. Opened once per connection (kept alive for it);
    # its tools are reused by every per-turn agent. Off unless BLENDER_MCP=1.
    mcp_tools: list = []
    mcp_client = None
    if os.environ.get("BLENDER_MCP", "0") == "1":
        try:
            from mcp import StdioServerParameters, stdio_client
            from strands.tools.mcp import MCPClient
            cmd = os.environ.get("BLENDER_MCP_CMD", "uvx")
            args = os.environ.get("BLENDER_MCP_ARGS", "blender-mcp").split()
            mcp_client = MCPClient(lambda: stdio_client(StdioServerParameters(command=cmd, args=args)))

            def _open_mcp():
                mcp_client.__enter__()              # start stdio session (kept open)
                return mcp_client.list_tools_sync()

            mcp_tools = await asyncio.to_thread(_open_mcp)
            print(f"[mcp] blender-mcp connected: {len(mcp_tools)} tools")
        except Exception as exc:  # noqa: BLE001 — Blender/MCP optional; agent still works
            await send({"type": "error", "message": f"Blender MCP unavailable: {exc!r}"})
            mcp_client, mcp_tools = None, []

    # Voice backends the client picks explicitly from a dropdown (no silent
    # auto-switch): "polly" (managed), "cloned" (Qwen/Magpie), "auto" (cloned ->
    # Polly fallback). filler_voice stays Polly for the instant opener.
    voices: dict = {}
    active_voice = {"name": None}
    filler_voice = None
    if TTS_ENABLED:
        from tts import PollyTTS, MagpieTTS, QwenTTS, FallbackTTS
        polly = None
        try:
            polly = PollyTTS(profile=PROFILE, region=REGION)
            voices["polly"] = polly       # Ruth, neural (also the filler + fallback)
            filler_voice = polly
            # Polly generative voices — more natural managed options in the dropdown.
            for key, vname, eng in [("polly-matthew", "Matthew", "generative"),
                                    ("polly-ruth-gen", "Ruth", "generative")]:
                voices[key] = PollyTTS(profile=PROFILE, region=REGION, voice=vname, engine=eng)
        except Exception as exc:  # noqa: BLE001
            await send({"type": "error", "message": f"Polly unavailable: {exc!r}"})
        cloned = None
        backend = os.environ.get("TTS_BACKEND", "polly").lower()
        if backend in ("qwen", "magpie"):
            try:
                cloned = QwenTTS() if backend == "qwen" else MagpieTTS()
                voices["cloned"] = cloned
            except Exception as exc:  # noqa: BLE001
                await send({"type": "error", "message": f"cloned voice unavailable: {exc!r}"})
        if cloned and polly:
            voices["auto"] = FallbackTTS(cloned, polly)
        # Default to "auto" (cloned with Polly fallback) for resilience — the
        # self-hosted cloned voice can hit a CUDA device-side assert on some
        # inputs and 500 until restarted; auto keeps audio flowing via Polly.
        active_voice["name"] = ("auto" if "auto" in voices
                                else "cloned" if "cloned" in voices
                                else "polly" if "polly" in voices else None)
    # Tell the client which voices exist + which is active (populates the dropdown).
    await send({"type": "voices", "available": list(voices), "active": active_voice["name"]})

    async def speak(text: str, backend=None, emph=_UNSET) -> None:
        b = backend or voices.get(active_voice["name"])
        if not (b and text.strip()):
            return
        try:
            audio, mime = await asyncio.to_thread(b.synthesize, text)
        except Exception as exc:  # noqa: BLE001 — don't let a TTS hiccup kill the turn
            await send({"type": "error", "message": f"TTS error: {exc!r}"})
            return
        ev = {"type": "audio", "mime": mime,
              "audio_b64": base64.b64encode(audio).decode()}
        # Inline-emphasis: carry the glow change on the clip so the client can
        # apply it exactly when this clause starts playing (None = clear).
        if emph is not _UNSET:
            ev["emph"] = emph
        await send(ev)

    # Single drainer: forwards events for the current turn, drops stale ones, and
    # owns the clause buffer / TTS so there is exactly one place that speaks.
    # buf/produced/spoken count CLEAN chars (emphasis markup already stripped);
    # emph_hold keeps a partial tag spanning token boundaries; pending_emph holds
    # (char_position, selection|None) so each glow change rides its clause's clip.
    buf = ""
    spoke = False
    emph_hold = ""
    produced = 0          # clean chars appended to the speak stream this turn
    spoken = 0            # clean chars already sent to speak() this turn
    pending_emph: list = []   # [(trigger_pos, selection|None)] not yet spoken

    async def drainer() -> None:
        nonlocal buf, spoke, emph_hold, produced, spoken
        while True:
            ev = await queue.get()
            kind, tid = ev[0], ev[1]
            if tid != state["turn"]:
                continue                       # event from a superseded turn — drop
            if kind == "token":
                items, emph_hold = _emph_scan(emph_hold + ev[2])
                for kind2, *rest in items:
                    if kind2 == "text" and rest[0]:
                        await send({"type": "token", "text": rest[0]})
                        buf += rest[0]
                        produced += len(rest[0])
                    elif kind2 == "open":
                        pending_emph.append((produced, rest[0]))
                    # "close" ([/emph]) is strip-only: the glow persists until the
                    # next emphasis (or a load/reset), so phrase+close in one clause
                    # still shows the glow rather than instantly clearing it.
                while (m := (_SENTENCE if spoke else _CLAUSE).match(buf)):
                    if state["turn"] != tid:   # interrupted mid-clause
                        buf = ""
                        break
                    boundary = spoken + m.end()
                    # glow changes whose tag sits in this clause ride its clip;
                    # the last one wins (it's the state by clause end).
                    emph = _UNSET
                    while pending_emph and pending_emph[0][0] < boundary:
                        emph = pending_emph.pop(0)[1]
                    await speak(m.group(1), emph=emph)
                    spoke = True
                    spoken = boundary
                    buf = buf[m.end():]
            elif kind == "say":                # immediate filler line — always Polly
                await speak(ev[2], backend=filler_voice)
            elif kind == "viewer":
                await send({"type": "viewer", "command": ev[2], "args": ev[3], "id": ev[4]})
            elif kind == "app":
                await send({"type": "app", "action": ev[2], "args": ev[3], "id": ev[4]})
            elif kind == "tool":
                await send({"type": "tool", "name": ev[2]})
            elif kind == "error":
                await send({"type": "error", "message": ev[2]})
            elif kind == "done":
                if state["turn"] == tid:
                    if emph_hold:              # an unterminated tag -> speak literally
                        buf += emph_hold
                    if buf.strip():
                        emph = _UNSET
                        while pending_emph:
                            emph = pending_emph.pop(0)[1]
                        await speak(buf, emph=emph)
                buf, spoke, emph_hold = "", False, ""
                produced, spoken = 0, 0
                pending_emph.clear()
                await send({"type": "done"})

    def start_turn(text: str) -> None:
        """Begin a new turn (synchronous: no await, so it can't interleave with
        the drainer). Supersedes any running turn; its events get dropped. Each
        turn runs its OWN agent seeded from committed history (Strands' Agent
        isn't reentrant); history is committed only when the turn finishes
        uninterrupted, so an interrupted turn doesn't pollute memory."""
        nonlocal buf, spoke, emph_hold, produced, spoken
        state["turn"] += 1
        tid = state["turn"]
        buf, spoke, emph_hold = "", False, ""
        produced, spoken = 0, 0
        pending_emph.clear()
        # The filler is a Polly clip for instant feedback. In "Art mode" (the pure
        # cloned voice) the user wants NO Polly at all, so skip it — the system
        # prompt's opener-first rule makes Art's own first clause the opening sound.
        if FILLER_ENABLED and active_voice["name"] != "cloned":
            queue.put_nowait(("say", tid, random.choice(_FILLERS)))
        _turn_var.set(tid)   # copied into the worker thread by create_task/to_thread
        turn_agent = build_agent(emit_viewer, on_event, emit_app=emit_app, profile=PROFILE,
                                 region=REGION, model_id=_model_id(), messages=list(history),
                                 extra_tools=mcp_tools, system_suffix=EMPH_MARKUP_PROMPT)

        async def run_agent():
            def work():
                try:
                    turn_agent(text)
                except Exception as exc:  # noqa: BLE001
                    loop.call_soon_threadsafe(queue.put_nowait, ("error", tid, repr(exc)))
                loop.call_soon_threadsafe(queue.put_nowait, ("done", tid))
            await asyncio.to_thread(work)
            if state["turn"] == tid:           # finished uninterrupted -> commit memory
                try:
                    history[:] = list(turn_agent.messages)
                except Exception:  # noqa: BLE001 — memory is best-effort
                    pass

        asyncio.create_task(run_agent())

    drain_task = asyncio.create_task(drainer())
    try:
        while True:
            msg = json.loads(await ws.receive_text())
            mtype = msg.get("type")
            if mtype in ("viewer_ack", "app_ack"):
                # Client reports whether it rendered a viewer command / performed an
                # app action. Resolve the waiting emit (by id) so the agent's tool
                # gets the real outcome. One id space covers both channels.
                cid = msg.get("id")
                with ack_lock:
                    slot = ack_pending.get(cid)
                    if slot is not None:
                        slot["result"] = {"ok": bool(msg.get("ok")), "error": msg.get("error")}
                        slot["event"].set()
                if not msg.get("ok"):
                    print(f"[{mtype}] {msg.get('command') or msg.get('action')} FAILED: {msg.get('error')}")
                continue
            if mtype == "set_voice":
                name = msg.get("backend")
                if name in voices:
                    active_voice["name"] = name
                    await send({"type": "voice", "active": name})
                else:
                    await send({"type": "error", "message": f"voice unavailable: {name}"})
            elif mtype == "interrupt":
                # Barge-in: supersede the running turn; the client already stopped
                # its own audio. The orphaned agent thread finishes in the
                # background and its events are dropped by id.
                state["turn"] += 1
                buf, spoke, emph_hold = "", False, ""
                produced, spoken = 0, 0
                pending_emph.clear()
                await send({"type": "interrupted"})
            elif mtype in ("user_text", "text"):
                text = (msg.get("text") or "").strip()
                if text:
                    start_turn(text)
            elif mtype == "user_audio":
                try:
                    from stt import transcribe_utterance
                    audio = base64.b64decode(msg.get("audio_b64", ""))
                    text = await transcribe_utterance(audio, profile=PROFILE, region=REGION)
                except Exception as exc:  # noqa: BLE001
                    await send({"type": "error", "message": f"STT failed: {exc!r}"})
                    continue
                await send({"type": "transcript", "text": text})
                if text.strip():
                    start_turn(text)
                else:
                    await send({"type": "done"})
            else:
                await send({"type": "error",
                            "message": "expected type=user_text, user_audio, or interrupt"})
    except WebSocketDisconnect:
        return
    except Exception as exc:  # noqa: BLE001
        await send({"type": "error", "message": repr(exc)})
    finally:
        drain_task.cancel()
        if mcp_client is not None:
            try:
                mcp_client.__exit__(None, None, None)   # close the MCP stdio session
            except Exception:  # noqa: BLE001
                pass


@app.websocket("/sonic")
async def sonic_ws(ws: WebSocket):
    """Amazon Nova 2 Sonic speech-to-speech backend (separate from /chat).

    Nova Sonic does ASR + reasoning + TTS in one bidirectional stream and drives
    the SAME Mol*/Blender surfaces via the provider-agnostic ToolBridge. Audio
    drives generation (push-to-talk); typed text is injected as context only.

    Client -> server:
        {"type":"audio_start"}                 begin a spoken turn
        {"type":"audio","pcm_b64":"..."}       16 kHz mono 16-bit PCM chunk (base64)
        {"type":"audio_end"}                   end the turn
        {"type":"user_text","text":"..."}      inject context (no spoken reply)
    Server -> client:
        {"type":"ready"} / {"type":"error","message":...}
        {"type":"transcript","text":...}       what the model heard (USER ASR)
        {"type":"token","text":...}            assistant reply text
        {"type":"audio","audio_b64":...,"mime":"audio/lpcm","sampleRate":24000}
        {"type":"viewer","command":...,"args":...}   VIEWER PROTOCOL (fire-and-forget)
        {"type":"tool", ...}                   a tool-call record (for display/logging)
    """
    await ws.accept()
    loop = asyncio.get_running_loop()
    out: asyncio.Queue = asyncio.Queue()
    send_lock = asyncio.Lock()

    async def send(obj: dict) -> None:
        async with send_lock:
            await ws.send_json(obj)

    try:
        from sonic import NovaSonicSession, SonicUnavailable
        from tool_bridge import (ToolBridge, viewer_tool_specs, app_tool_specs,
                                 blender_tool_specs)
        from system_prompt import SYSTEM_PROMPT
    except Exception as exc:  # noqa: BLE001
        await send({"type": "error", "message": f"sonic backend import failed: {exc!r}"})
        await ws.close()
        return

    # Fire-and-forget viewer emit (NO blocking ACK — the realtime path must not
    # stall). Tool-call records are surfaced so the UI can show every request.
    def emit_viewer(command: str, args: dict) -> None:
        out.put_nowait({"type": "viewer", "command": command, "args": args})

    # Fire-and-forget app/avatar action emit (the APP PROTOCOL); realtime path,
    # so no ack wait — the client acts when it receives it.
    def emit_app(action: str, args: dict) -> None:
        out.put_nowait({"type": "app", "action": action, "args": args})

    def on_log(rec: dict) -> None:
        out.put_nowait({"type": "tool", **rec})

    # Optional Blender via blender-mcp (best-effort; degrades to logged-only).
    tool_specs = list(viewer_tool_specs()) + list(app_tool_specs())
    blender_dispatch = None
    mcp_client = None
    if os.environ.get("BLENDER_MCP", "0") == "1":
        try:
            import uuid as _uuid
            from mcp import StdioServerParameters, stdio_client
            from strands.tools.mcp import MCPClient
            cmd = os.environ.get("BLENDER_MCP_CMD", "uvx")
            args = os.environ.get("BLENDER_MCP_ARGS", "blender-mcp").split()
            mcp_client = MCPClient(lambda: stdio_client(StdioServerParameters(command=cmd, args=args)))
            mcp_tools = await asyncio.to_thread(lambda: (mcp_client.__enter__(), mcp_client.list_tools_sync())[1])
            tool_specs += blender_tool_specs(mcp_tools)

            def blender_dispatch(name: str, tool_input: dict):  # noqa: F811
                return mcp_client.call_tool_sync(tool_use_id=str(_uuid.uuid4()), name=name, arguments=tool_input)
        except Exception as exc:  # noqa: BLE001 — Blender optional
            await send({"type": "error", "message": f"Blender MCP unavailable: {exc!r}"})
            mcp_client, blender_dispatch = None, None

    bridge = ToolBridge(emit_viewer=emit_viewer, emit_app=emit_app,
                        blender_dispatch=blender_dispatch, on_log=on_log)

    # Session callbacks enqueue onto the single ordered outbound queue.
    session = NovaSonicSession(
        tool_specs=tool_specs, tool_dispatch=bridge.dispatch, system_prompt=SYSTEM_PROMPT,
        region=REGION, profile=PROFILE,
        on_text=lambda role, text: out.put_nowait(
            {"type": "transcript", "text": text} if role == "USER" else {"type": "token", "text": text})
        if text.strip() else None,
        on_audio=lambda b64: out.put_nowait({"type": "audio", "audio_b64": b64,
                                             "mime": "audio/lpcm", "sampleRate": 24000}),
        on_tool=lambda rec: None,   # tool records already surfaced via on_log
        on_error=lambda msg: out.put_nowait({"type": "error", "message": msg}))

    async def drainer() -> None:
        while True:
            await send(await out.get())

    drain_task = asyncio.create_task(drainer())
    try:
        await session.start()
        await send({"type": "ready"})
        while True:
            msg = json.loads(await ws.receive_text())
            mtype = msg.get("type")
            if mtype == "audio_start":
                await session.start_audio()
            elif mtype == "audio":
                await session.send_audio(msg.get("pcm_b64", ""))
            elif mtype == "audio_end":
                await session.end_audio()
            elif mtype in ("user_text", "text"):
                await session.send_text((msg.get("text") or "").strip())
            elif mtype == "viewer_ack":
                continue   # fire-and-forget path; ignore client render acks
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001
        try:
            await send({"type": "error", "message": repr(exc)})
        except Exception:  # noqa: BLE001
            pass
    finally:
        drain_task.cancel()
        try:
            await session.close()
        except Exception:  # noqa: BLE001
            pass
        if mcp_client is not None:
            try:
                mcp_client.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass


@app.post("/agent/once")
async def agent_once(payload: dict = Body(...)):
    """Non-streaming one-shot for simple clients (Python/Unity): returns the full
    reply text plus the ordered list of viewer commands the agent emitted."""
    text = (payload or {}).get("text", "").strip()
    if not text:
        return JSONResponse({"error": "missing 'text'"}, status_code=400)

    chunks: list[str] = []
    cmds: list[dict] = []
    app_cmds: list[dict] = []

    def emit_viewer(command: str, args: dict) -> str:
        cmds.append({"command": command, "args": args})
        return f"sent '{command}' to the viewer."

    def emit_app(action: str, args: dict) -> str:
        app_cmds.append({"action": action, "args": args})
        return f"sent '{action}' to the app."

    def on_event(**kw) -> None:
        if kw.get("data"):
            chunks.append(kw["data"])

    try:
        agent = build_agent(emit_viewer, on_event, emit_app=emit_app, profile=PROFILE,
                            region=REGION, model_id=_model_id())
        await asyncio.to_thread(agent, text)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": repr(exc)}, status_code=500)
    return JSONResponse({"text": "".join(chunks), "viewer_commands": cmds,
                         "app_actions": app_cmds})


if WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


def main() -> None:
    global PROFILE, REGION, MODEL_ID
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", default=PROFILE)
    ap.add_argument("--region", default=REGION)
    ap.add_argument("--model-id", default=MODEL_ID)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()
    PROFILE, REGION, MODEL_ID = args.profile, args.region, args.model_id

    import uvicorn
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
