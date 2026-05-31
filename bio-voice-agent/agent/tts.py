"""Text-to-speech backends for the voice-out path.

Every backend implements one method: `synthesize(text) -> (audio_bytes, mime)`.
server.py sends the per-clip mime to the browser, so backends can differ in
format (MP3 vs WAV) and a fallback can swap between them transparently.

Backends:
  * PollyTTS  — Amazon Polly (GPU-free, on-AWS). Default. No voice cloning.
  * MagpieTTS — NVIDIA Magpie TTS Zeroshot (clones a voice from a reference clip),
                via a self-hosted Speech NIM or the NVIDIA-hosted endpoint.
  * QwenTTS   — a self-hosted Qwen3-TTS HTTP server (clones; no key, open weights).

Voice cloning is an OPTION with Polly as the safety net: pick the primary with
TTS_BACKEND=polly|magpie|qwen; any non-Polly primary is wrapped so that if it is
misconfigured or errors at runtime, that clip is spoken by Polly instead — audio
never goes silent. So "keep the current voice as fallback" is automatic.

Reference clip for cloning: 16-bit mono WAV, >=22.05 kHz, ~3-10 s of clean speech.
"""

from __future__ import annotations

import io
import json
import os
import urllib.request
import wave

import boto3

VOICE = os.environ.get("POLLY_VOICE", "Ruth")     # neural; see .env.example
ENGINE = os.environ.get("POLLY_ENGINE", "neural")

Clip = tuple[bytes, str]   # (audio_bytes, mime)


class PollyTTS:
    def __init__(self, profile: str | None = None, region: str = "us-west-2",
                 voice: str = VOICE, engine: str = ENGINE):
        session = boto3.Session(profile_name=profile, region_name=region)
        self.client = session.client("polly")
        self.voice = voice
        self.engine = engine

    def synthesize(self, text: str) -> Clip:
        resp = self.client.synthesize_speech(
            Text=text, VoiceId=self.voice, Engine=self.engine,
            OutputFormat="mp3", TextType="text")
        return resp["AudioStream"].read(), "audio/mpeg"


class MagpieTTS:
    """NVIDIA Magpie TTS Zeroshot — clones the voice in MAGPIE_AUDIO_PROMPT.

    Env: MAGPIE_AUDIO_PROMPT (reference WAV, required), MAGPIE_PROMPT_TRANSCRIPT,
    MAGPIE_URI (default hosted NVCF; set to a self-hosted NIM host:50051),
    MAGPIE_FUNCTION_ID + NVIDIA_API_KEY/NGC_API_KEY (hosted only),
    MAGPIE_VOICE, MAGPIE_QUALITY (1-40).
    """

    SAMPLE_RATE = 22050

    def __init__(self):
        import riva.client  # nvidia-riva-client; optional dep, imported lazily

        self.prompt_file = os.environ.get("MAGPIE_AUDIO_PROMPT")
        if not self.prompt_file or not os.path.exists(self.prompt_file):
            raise RuntimeError("MAGPIE_AUDIO_PROMPT must point to a reference WAV "
                               "(16-bit mono, >=22.05kHz, 3-10s) to clone a voice")
        self.transcript = os.environ.get("MAGPIE_PROMPT_TRANSCRIPT", "")
        self.voice = os.environ.get("MAGPIE_VOICE", "Magpie-ZeroShot.EN-US")
        self.quality = int(os.environ.get("MAGPIE_QUALITY", "20"))
        self.encoding = riva.client.AudioEncoding.LINEAR_PCM

        uri = os.environ.get("MAGPIE_URI", "grpc.nvcf.nvidia.com:443")
        key = os.environ.get("NVIDIA_API_KEY") or os.environ.get("NGC_API_KEY")
        fn_id = os.environ.get("MAGPIE_FUNCTION_ID")
        metadata = []
        hosted = "nvcf.nvidia.com" in uri
        if hosted:  # NVIDIA-hosted endpoint needs the function-id + bearer key
            if not (key and fn_id):
                raise RuntimeError("hosted Magpie needs NVIDIA_API_KEY/NGC_API_KEY "
                                   "and MAGPIE_FUNCTION_ID (model's API tab on build.nvidia.com)")
            metadata = [["function-id", fn_id], ["authorization", f"Bearer {key}"]]
        auth = riva.client.Auth(uri=uri, use_ssl=hosted, metadata_args=metadata)
        self.service = riva.client.SpeechSynthesisService(auth)

    def synthesize(self, text: str) -> Clip:
        resp = self.service.synthesize(
            text, self.voice, "en-US",
            sample_rate_hz=self.SAMPLE_RATE, encoding=self.encoding,
            zero_shot_audio_prompt_file=self.prompt_file,
            zero_shot_quality=self.quality,
            zero_shot_transcript=self.transcript or None)
        return _pcm_to_wav(resp.audio, self.SAMPLE_RATE), "audio/wav"


class QwenTTS:
    """Self-hosted Qwen3-TTS HTTP server (open weights, no key). Clones the voice
    configured on the server side. Contract: POST {QWEN_TTS_URL}/synthesize with
    JSON {"text": ...} returns audio/wav bytes. Set QWEN_TTS_URL to the GPU box."""

    def __init__(self):
        self.url = os.environ.get("QWEN_TTS_URL", "").rstrip("/")
        if not self.url:
            raise RuntimeError("QWEN_TTS_URL must point to the Qwen3-TTS server")
        self.timeout = int(os.environ.get("QWEN_TTS_TIMEOUT", "30"))

    def synthesize(self, text: str) -> Clip:
        req = urllib.request.Request(
            f"{self.url}/synthesize",
            data=json.dumps({"text": text}).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return resp.read(), "audio/wav"


class FallbackTTS:
    """Try the cloned-voice primary; if it errors, speak that clip with Polly so
    audio never breaks. Keeps the current voice as an automatic safety net."""

    def __init__(self, primary, fallback: PollyTTS):
        self.primary = primary
        self.fallback = fallback
        self._warned = False

    def synthesize(self, text: str) -> Clip:
        try:
            return self.primary.synthesize(text)
        except Exception as exc:  # noqa: BLE001
            if not self._warned:
                print(f"[tts] primary backend failed, falling back to Polly: {exc!r}")
                self._warned = True
            return self.fallback.synthesize(text)


def _pcm_to_wav(pcm: bytes, rate: int) -> bytes:
    """Wrap raw 16-bit mono LINEAR_PCM in a WAV header so a browser can play it."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def make_tts(profile: str | None = None, region: str = "us-west-2"):
    """Build the TTS backend selected by TTS_BACKEND (polly|magpie|qwen).

    Polly is the default and the universal fallback: a cloned-voice primary is
    wrapped so misconfiguration or runtime errors degrade to Polly rather than
    silence. If the primary can't even be constructed, we return Polly outright.
    """
    polly = PollyTTS(profile=profile, region=region)
    backend = os.environ.get("TTS_BACKEND", "polly").lower()
    if backend == "polly":
        return polly
    try:
        primary = MagpieTTS() if backend == "magpie" else QwenTTS()
    except Exception as exc:  # noqa: BLE001 — bad/missing config -> just use Polly
        print(f"[tts] TTS_BACKEND={backend} unavailable ({exc!r}); using Polly")
        return polly
    return FallbackTTS(primary, polly)
