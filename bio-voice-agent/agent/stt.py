"""Amazon Transcribe streaming STT for push-to-talk voice input.

`transcribe_utterance(audio_bytes, ...)` decodes a recorded browser utterance
(webm/opus, mp4, etc.) to 16 kHz mono PCM with ffmpeg, streams it to Amazon
Transcribe, and returns the final transcript. On-AWS, GPU-free.

Credentials: the awscrt-based SDK doesn't read boto3 SSO profiles itself, so we
resolve frozen creds through boto3 and hand them over via StaticCredentialResolver
(this is the seam that makes the hackathon SSO profile work — verified).
"""

from __future__ import annotations

import asyncio
import subprocess

import boto3
from amazon_transcribe.auth import StaticCredentialResolver
from amazon_transcribe.client import TranscribeStreamingClient
from amazon_transcribe.handlers import TranscriptResultStreamHandler
from amazon_transcribe.model import TranscriptEvent

SAMPLE_RATE = 16000


def _decode_to_pcm(audio: bytes) -> bytes:
    """ffmpeg: any browser audio container -> 16 kHz mono signed-16 LE PCM."""
    p = subprocess.run(
        ["ffmpeg", "-i", "pipe:0", "-ar", str(SAMPLE_RATE), "-ac", "1",
         "-f", "s16le", "pipe:1"],
        input=audio, capture_output=True,
    )
    if p.returncode != 0:
        raise RuntimeError("ffmpeg decode failed: "
                           + p.stderr.decode("utf-8", "ignore")[-300:])
    return p.stdout


class _Collector(TranscriptResultStreamHandler):
    def __init__(self, stream):
        super().__init__(stream)
        self.parts: list[str] = []

    async def handle_transcript_event(self, event: TranscriptEvent):
        for r in event.transcript.results:
            if not r.is_partial and r.alternatives:
                self.parts.append(r.alternatives[0].transcript)


async def transcribe_utterance(audio: bytes, *, profile: str | None = None,
                               region: str = "us-west-2") -> str:
    """Decode + transcribe one recorded utterance; return the final transcript."""
    pcm = await asyncio.to_thread(_decode_to_pcm, audio)
    if not pcm:
        return ""
    creds = (boto3.Session(profile_name=profile, region_name=region)
             .get_credentials().get_frozen_credentials())
    client = TranscribeStreamingClient(
        region=region,
        credential_resolver=StaticCredentialResolver(
            creds.access_key, creds.secret_key, creds.token),
    )
    stream = await client.start_stream_transcription(
        language_code="en-US", media_sample_rate_hz=SAMPLE_RATE, media_encoding="pcm")

    async def feed():
        chunk = 8192
        for i in range(0, len(pcm), chunk):
            await stream.input_stream.send_audio_event(audio_chunk=pcm[i:i + chunk])
        await stream.input_stream.end_stream()

    collector = _Collector(stream.output_stream)
    await asyncio.gather(feed(), collector.handle_events())
    return " ".join(collector.parts).strip()
