"""Amazon Nova 2 Sonic backend — real-time speech-to-speech over Bedrock.

Nova 2 Sonic (`amazon.nova-2-sonic-v1:0`) is a *speech-to-speech* model: a single
bidirectional HTTP/2 stream does ASR + reasoning + TTS, with native turn
detection and function calling. This module wraps that stream so the FastAPI
server can bridge a browser (text and/or mic audio) to the model, and so the
model's tool calls flow through the provider-agnostic `ToolBridge` to drive the
Mol* viewer / Blender (see tool_bridge.py).

It is deliberately decoupled from transport (no FastAPI here) and from the tool
surface (injected ToolBridge), so the voice model can be swapped later and a
separate vision model added (see `analyze_image` placeholder at the bottom).

Dependency (heavy, separate from the rest of the repo — install only to use
this backend):  pip install aws-sdk-bedrock-runtime  (+ smithy-aws-core, awscrt)
The bidirectional API is NOT in boto3; it needs the experimental awslabs SDK.

Nothing here is hardcoded: model id, region and voice come from env / args.

Protocol reference: docs.aws.amazon.com/nova/latest/nova2-userguide/ +
aws-samples/amazon-nova-samples speech-to-speech/amazon-nova-2-sonic.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import uuid
from typing import Awaitable, Callable

log = logging.getLogger("sonic")

DEFAULT_MODEL_ID = "amazon.nova-2-sonic-v1:0"
DEFAULT_VOICE = "matthew"
INPUT_SAMPLE_RATE = 16000     # mic audio we send (LPCM 16-bit mono)
OUTPUT_SAMPLE_RATE = 24000    # audio Nova returns (LPCM 16-bit mono)


class SonicUnavailable(RuntimeError):
    """Raised when the experimental Bedrock bidirectional SDK isn't installed."""


def _import_sdk():
    """Import the experimental bidirectional SDK, with a clear message if absent."""
    try:
        from aws_sdk_bedrock_runtime.client import (  # type: ignore
            BedrockRuntimeClient, InvokeModelWithBidirectionalStreamOperationInput)
        from aws_sdk_bedrock_runtime.models import (  # type: ignore
            InvokeModelWithBidirectionalStreamInputChunk, BidirectionalInputPayloadPart)
        from aws_sdk_bedrock_runtime.config import Config  # type: ignore
        from smithy_aws_core.identity.environment import EnvironmentCredentialsResolver  # type: ignore
    except ImportError as exc:  # noqa: BLE001
        raise SonicUnavailable(
            "Nova Sonic backend needs the experimental Bedrock bidirectional SDK. "
            "Install it:  pip install aws-sdk-bedrock-runtime  "
            f"(import failed: {exc})") from exc
    return (BedrockRuntimeClient, InvokeModelWithBidirectionalStreamOperationInput,
            InvokeModelWithBidirectionalStreamInputChunk, BidirectionalInputPayloadPart,
            Config, EnvironmentCredentialsResolver)


def ensure_env_credentials(profile: str | None, region: str) -> None:
    """Nova's EnvironmentCredentialsResolver reads AWS_* env vars, not SSO
    profiles. Resolve creds via boto3 (honoring AWS_PROFILE / SSO / instance
    role) and export them, so local SSO and on-EC2 instance roles both work
    without ever hardcoding a key. No-op if env creds are already present."""
    if os.environ.get("AWS_ACCESS_KEY_ID") and os.environ.get("AWS_SECRET_ACCESS_KEY"):
        os.environ.setdefault("AWS_DEFAULT_REGION", region)
        return
    import boto3
    session = boto3.Session(profile_name=profile) if profile else boto3.Session()
    creds = session.get_credentials()
    if creds is None:
        raise SonicUnavailable("no AWS credentials found (set a profile or env keys)")
    frozen = creds.get_frozen_credentials()
    os.environ["AWS_ACCESS_KEY_ID"] = frozen.access_key
    os.environ["AWS_SECRET_ACCESS_KEY"] = frozen.secret_key
    if frozen.token:
        os.environ["AWS_SESSION_TOKEN"] = frozen.token
    os.environ["AWS_DEFAULT_REGION"] = region


class NovaSonicSession:
    """One bidirectional Nova 2 Sonic conversation.

    Callbacks (all called from the response loop; keep them quick / non-blocking):
      on_text(role, text)   role is "USER" (ASR transcript) or "ASSISTANT" (reply)
      on_audio(b64_pcm)     24 kHz 16-bit mono LPCM, base64
      on_tool(record)       a dict {tool, input, status, ...} for every tool call
      on_interrupt()        barge-in detected by the model
      on_error(message)
      on_completion()       end of a response turn
    """

    def __init__(self, *, tool_specs: list[dict], tool_dispatch: Callable[[str, dict], dict],
                 system_prompt: str, model_id: str | None = None, region: str = "us-west-2",
                 profile: str | None = None, voice: str | None = None,
                 on_text: Callable[[str, str], Awaitable | None] | None = None,
                 on_audio: Callable[[str], Awaitable | None] | None = None,
                 on_tool: Callable[[dict], Awaitable | None] | None = None,
                 on_interrupt: Callable[[], Awaitable | None] | None = None,
                 on_error: Callable[[str], Awaitable | None] | None = None,
                 on_completion: Callable[[], Awaitable | None] | None = None):
        self.model_id = model_id or os.environ.get("NOVA_SONIC_MODEL_ID") or DEFAULT_MODEL_ID
        self.region = os.environ.get("NOVA_SONIC_REGION") or region
        self.profile = profile
        self.voice = voice or os.environ.get("NOVA_SONIC_VOICE_ID") or DEFAULT_VOICE
        self.system_prompt = system_prompt
        self.tool_specs = tool_specs
        self.tool_dispatch = tool_dispatch

        self._cb = {"text": on_text, "audio": on_audio, "tool": on_tool,
                    "interrupt": on_interrupt, "error": on_error, "completion": on_completion}

        self.prompt_name = str(uuid.uuid4())
        self.is_active = False
        self._client = None
        self._stream = None
        self._send_lock = asyncio.Lock()
        self._resp_task: asyncio.Task | None = None
        self._role = "ASSISTANT"
        self._audio_content_name: str | None = None
        # pending tool use, resolved on contentEnd type TOOL
        self._tool_use: dict | None = None

    # -- low level ---------------------------------------------------------

    async def _send(self, event: dict) -> None:
        (_, _, Chunk, Payload, *_rest) = self._sdk
        data = json.dumps(event).encode("utf-8")
        async with self._send_lock:
            await self._stream.input_stream.send(Chunk(value=Payload(bytes_=data)))
        # The bidirectional stream needs each control event flushed as its own
        # frame; firing them back-to-back without yielding can stop the model
        # from ever generating. A small gap fixes it (the official samples do
        # the same). Audio chunks are ~64 ms apart already, so this is harmless.
        await asyncio.sleep(0.02)

    async def _emit_cb(self, key: str, *args) -> None:
        cb = self._cb.get(key)
        if cb is None:
            return
        res = cb(*args)
        if asyncio.iscoroutine(res):
            await res

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        self._sdk = _import_sdk()
        (BedrockRuntimeClient, OpInput, _Chunk, _Payload, Config, EnvCreds) = self._sdk
        ensure_env_credentials(self.profile, self.region)
        self._client = BedrockRuntimeClient(config=Config(
            endpoint_uri=f"https://bedrock-runtime.{self.region}.amazonaws.com",
            region=self.region,
            aws_credentials_identity_resolver=EnvCreds()))
        self._stream = await self._client.invoke_model_with_bidirectional_stream(
            OpInput(model_id=self.model_id))
        self.is_active = True

        await self._send({"event": {"sessionStart": {
            "inferenceConfiguration": {"maxTokens": 1024, "topP": 0.9, "temperature": 0.7},
            "turnDetectionConfiguration": {"endpointingSensitivity": "HIGH"}}}})

        prompt_start: dict = {"event": {"promptStart": {
            "promptName": self.prompt_name,
            "textOutputConfiguration": {"mediaType": "text/plain"},
            "audioOutputConfiguration": {"mediaType": "audio/lpcm", "sampleRateHertz": OUTPUT_SAMPLE_RATE,
                                         "sampleSizeBits": 16, "channelCount": 1, "voiceId": self.voice,
                                         "encoding": "base64", "audioType": "SPEECH"}}}}
        if self.tool_specs:
            prompt_start["event"]["promptStart"]["toolUseOutputConfiguration"] = {"mediaType": "application/json"}
            prompt_start["event"]["promptStart"]["toolConfiguration"] = {"tools": self.tool_specs}
        await self._send(prompt_start)

        await self._text_turn(self.system_prompt, role="SYSTEM")
        # The text-driven path also primes an (optionally empty) SYSTEM_SPEECH
        # content; without it Nova 2 Sonic counts input usage but never generates.
        await self._text_turn(os.environ.get("NOVA_SONIC_SPEECH_PROMPT", ""), role="SYSTEM_SPEECH")
        self._resp_task = asyncio.create_task(self._process_responses())

    async def _text_turn(self, text: str, role: str) -> None:
        cname = str(uuid.uuid4())
        # Only the live USER turn is interactive; preloaded SYSTEM context is not.
        # (A SYSTEM block marked interactive stops the model from ever generating.)
        interactive = role == "USER"
        await self._send({"event": {"contentStart": {
            "promptName": self.prompt_name, "contentName": cname, "type": "TEXT",
            "interactive": interactive, "role": role,
            "textInputConfiguration": {"mediaType": "text/plain"}}}})
        await self._send({"event": {"textInput": {
            "promptName": self.prompt_name, "contentName": cname, "content": text}}})
        await self._send({"event": {"contentEnd": {
            "promptName": self.prompt_name, "contentName": cname}}})

    async def send_text(self, text: str) -> None:
        """Send a typed user turn (also exercises the model + tools without audio)."""
        if self.is_active and text.strip():
            await self._text_turn(text, role="USER")

    # -- audio input -------------------------------------------------------

    async def start_audio(self) -> None:
        self._audio_content_name = str(uuid.uuid4())
        await self._send({"event": {"contentStart": {
            "promptName": self.prompt_name, "contentName": self._audio_content_name,
            "type": "AUDIO", "interactive": True, "role": "USER",
            "audioInputConfiguration": {"mediaType": "audio/lpcm", "sampleRateHertz": INPUT_SAMPLE_RATE,
                                        "sampleSizeBits": 16, "channelCount": 1,
                                        "audioType": "SPEECH", "encoding": "base64"}}}})

    async def send_audio(self, pcm_b64: str) -> None:
        """Send one chunk of mic audio (already base64-encoded 16 kHz LPCM)."""
        if self.is_active and self._audio_content_name:
            await self._send({"event": {"audioInput": {
                "promptName": self.prompt_name, "contentName": self._audio_content_name,
                "content": pcm_b64}}})

    async def end_audio(self) -> None:
        if self._audio_content_name:
            await self._send({"event": {"contentEnd": {
                "promptName": self.prompt_name, "contentName": self._audio_content_name}}})
            self._audio_content_name = None

    # -- responses ---------------------------------------------------------

    async def _process_responses(self) -> None:
        try:
            while self.is_active:
                output = await self._stream.await_output()
                result = await output[1].receive()
                if not (result.value and result.value.bytes_):
                    continue
                data = json.loads(result.value.bytes_.decode("utf-8"))
                ev = data.get("event")
                if not ev:
                    log.debug("non-event chunk: %s", str(data)[:300])
                    continue
                log.debug("event: %s", list(ev.keys()))

                if "contentStart" in ev:
                    self._role = ev["contentStart"].get("role", self._role)
                elif "textOutput" in ev:
                    text = ev["textOutput"]["content"]
                    role = ev["textOutput"].get("role", self._role)
                    if '{ "interrupted" : true }' in text:
                        await self._emit_cb("interrupt")
                    else:
                        await self._emit_cb("text", role, text)
                elif "audioOutput" in ev:
                    await self._emit_cb("audio", ev["audioOutput"]["content"])
                elif "toolUse" in ev:
                    self._tool_use = ev["toolUse"]
                elif "contentEnd" in ev and ev["contentEnd"].get("type") == "TOOL":
                    await self._handle_tool_use()
                elif "completionEnd" in ev:
                    await self._emit_cb("completion")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("response loop error: %r", exc)
            await self._emit_cb("error", repr(exc))
        finally:
            self.is_active = False

    async def _handle_tool_use(self) -> None:
        tu = self._tool_use or {}
        self._tool_use = None
        name = tu.get("toolName", "")
        tool_use_id = tu.get("toolUseId", "")
        try:
            args = json.loads(tu.get("content") or "{}")
        except (TypeError, json.JSONDecodeError):
            args = {}
        try:
            result = self.tool_dispatch(name, args)   # ToolBridge.dispatch (fast, fire-and-forget)
        except Exception as exc:  # noqa: BLE001
            result = {"status": "error", "message": repr(exc)}
        await self._emit_cb("tool", {"tool": name, "input": args, **result})
        await self._send_tool_result(tool_use_id, result)

    async def _send_tool_result(self, tool_use_id: str, result: dict) -> None:
        cname = str(uuid.uuid4())
        await self._send({"event": {"contentStart": {
            "promptName": self.prompt_name, "contentName": cname, "interactive": False,
            "type": "TOOL", "role": "TOOL",
            "toolResultInputConfiguration": {"toolUseId": tool_use_id, "type": "TEXT",
                                             "textInputConfiguration": {"mediaType": "text/plain"}}}}})
        await self._send({"event": {"toolResult": {
            "promptName": self.prompt_name, "contentName": cname, "content": json.dumps(result)}}})
        await self._send({"event": {"contentEnd": {
            "promptName": self.prompt_name, "contentName": cname}}})

    async def close(self) -> None:
        if not self.is_active and self._stream is None:
            return
        try:
            await self._send({"event": {"promptEnd": {"promptName": self.prompt_name}}})
            await self._send({"event": {"sessionEnd": {}}})
            await self._stream.input_stream.close()
        except Exception:  # noqa: BLE001 — best-effort teardown
            pass
        self.is_active = False
        if self._resp_task and not self._resp_task.done():
            self._resp_task.cancel()


# --- vision extension point (future) -------------------------------------
# A separate vision model (e.g. a Nova multimodal / Claude vision call on a
# viewer screenshot) plugs in here without touching the speech path: the web
# client would POST a screenshot, this returns a description that gets injected
# as a USER text turn (session.send_text) so Sonic can talk about it.
async def analyze_image(image_b64: str, *, profile=None, region="us-west-2") -> str:  # noqa: ARG001
    raise NotImplementedError("vision analysis not implemented yet — see sonic.py")


# --- headless smoke test (validates the live stream + tool bridge) --------
def _spoken_pcm(text: str, *, profile: str | None, region: str) -> bytes:
    """Synthesize `text` with Polly and return 16 kHz mono 16-bit PCM + 1 s of
    trailing silence (so Nova's turn-detection fires). Used only by the smoke."""
    import subprocess
    import boto3
    sess = boto3.Session(profile_name=profile) if profile else boto3.Session()
    mp3 = sess.client("polly", region_name=region).synthesize_speech(
        Text=text, OutputFormat="mp3", VoiceId="Joanna", Engine="neural")["AudioStream"].read()
    pcm = subprocess.run(["ffmpeg", "-i", "pipe:0", "-f", "s16le", "-ac", "1", "-ar", "16000", "-"],
                         input=mp3, capture_output=True).stdout
    return pcm + b"\x00" * (16000 * 2)


async def _smoke() -> int:
    """End-to-end check against the LIVE model: speak a 'load a structure'
    request as audio (text turns don't elicit a response — audio drives
    generation), and assert we get assistant text, output audio, AND that the
    load_structure tool fired through the bridge to a viewer emit."""
    from tool_bridge import ToolBridge, viewer_tool_specs

    region = os.environ.get("AWS_REGION", "us-west-2")
    profile = os.environ.get("AWS_PROFILE")
    emitted: list = []
    saw = {"text": False, "audio": 0, "tool": None}
    done = asyncio.Event()
    bridge = ToolBridge(emit_viewer=lambda c, a: emitted.append((c, a)))

    async def on_text(role, text):
        if role == "ASSISTANT" and text.strip():
            saw["text"] = True
        if text.strip():
            print(f"  [{role}] {text}")

    s = NovaSonicSession(
        tool_specs=viewer_tool_specs(), tool_dispatch=bridge.dispatch,
        system_prompt=("You drive a molecular viewer. When asked to show or load a structure, "
                       "CALL the load_structure tool with its PDB id, then answer in one sentence."),
        region=region, profile=profile,
        on_text=on_text,
        on_audio=lambda _b: saw.__setitem__("audio", saw["audio"] + 1),
        on_tool=lambda rec: (saw.__setitem__("tool", rec.get("tool")), print(f"  [tool] {rec}")),
        on_completion=lambda: done.set(),
        on_error=lambda m: (print(f"  [ERROR] {m}"), done.set()))

    pcm = _spoken_pcm("Please load the ubiquitin structure, PDB 1 U B Q, into the viewer.",
                      profile=profile, region=region)
    await s.start()
    await s.start_audio()
    for i in range(0, len(pcm), 2048):
        await s.send_audio(base64.b64encode(pcm[i:i + 2048]).decode())
        await asyncio.sleep(0.01)
    await s.end_audio()
    try:
        await asyncio.wait_for(done.wait(), timeout=30)
    except asyncio.TimeoutError:
        pass   # completionEnd doesn't always fire; we judge by what we saw
    await asyncio.sleep(0.5)
    await s.close()

    print(f"\nRESULT: assistant_text={saw['text']} audio_chunks={saw['audio']} "
          f"tool={saw['tool']} viewer_emits={emitted}")
    ok = saw["text"] and saw["audio"] > 0 and any(c == "load_structure" for c, _ in emitted)
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(asyncio.run(_smoke()))
