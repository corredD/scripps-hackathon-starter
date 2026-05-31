"""Real-time voice pipeline (Pipecat) — the voice layer over the proven brain.

   ┌─────────┐   audio   ┌──────────┐ text ┌───────────────┐ text ┌──────────┐ audio
   │ browser │──────────▶│   STT    │─────▶│ BedrockBrain  │─────▶│   TTS    │──────▶ browser
   │ (mic)   │◀──────────│ Transcribe│      │ (LLM + tools) │      │  Polly   │
   └─────────┘           └──────────┘      └───────────────┘      └──────────┘
              WebsocketServerTransport + Silero VAD give barge-in / interruptions.

STATUS: this is the integration target for the voice loop. The brain, tools,
image, and WebSocket text path are all proven (see smoke_test.py / server.py).
This file is wired against Pipecat's documented APIs but must be run and pinned
on the target machine — Pipecat's module paths move between releases, and the
mic/TTS loop can only be exercised with a browser + microphone.

    pip install "pipecat-ai[aws,silero,websocket]"
    AWS_REGION=us-west-2 python pipeline.py     # creds via boto3 chain / instance profile

Managed path (GPU-free, default): Amazon Transcribe + Amazon Polly.
Self-hosted path: replace the STT/TTS services with the NVIDIA NIM endpoints
(see docker-compose.yml) once GPU quota lands.
"""

from __future__ import annotations

import asyncio
import os

from pipecat.frames.frames import (
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    TextFrame,
    TranscriptionFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineTask
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.aws.stt import AWSTranscribeSTTService
from pipecat.services.aws.tts import AWSPollyTTSService
from pipecat.transports.network.websocket_server import WebsocketServerTransport

from bedrock_llm import BedrockBrain

REGION = os.environ.get("AWS_REGION", "us-west-2")
POLLY_VOICE = os.environ.get("POLLY_VOICE", "Ruth")  # neural; also emits visemes


class BedrockBrainProcessor(FrameProcessor):
    """Bridges Pipecat frames to our hand-rolled streaming Bedrock brain.

    Consumes a final TranscriptionFrame, streams Claude's reply as TextFrames
    (which the downstream Polly service speaks), and emits the
    LLMFullResponse{Start,End} markers Pipecat uses for interruption handling.
    The blocking boto3 generator is pumped on a worker thread so the event
    loop stays responsive (needed for barge-in).
    """

    def __init__(self, brain: BedrockBrain):
        super().__init__()
        self._brain = brain

    async def process_frame(self, frame, direction: FrameDirection):
        await super().process_frame(frame, direction)

        if not isinstance(frame, TranscriptionFrame) or not frame.text.strip():
            await self.push_frame(frame, direction)
            return

        await self.push_frame(LLMFullResponseStartFrame())
        queue: asyncio.Queue = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def pump():
            for ev in self._brain.stream(frame.text):
                if ev.type == "text":
                    loop.call_soon_threadsafe(queue.put_nowait, ev.text)
            loop.call_soon_threadsafe(queue.put_nowait, None)

        loop.run_in_executor(None, pump)
        while (chunk := await queue.get()) is not None:
            await self.push_frame(TextFrame(chunk))
        await self.push_frame(LLMFullResponseEndFrame())


async def main():
    transport = WebsocketServerTransport(host="0.0.0.0", port=8765)
    stt = AWSTranscribeSTTService(region=REGION)          # boto3 cred chain
    tts = AWSPollyTTSService(region=REGION, voice_id=POLLY_VOICE)
    brain = BedrockBrainProcessor(BedrockBrain(region=REGION))

    pipeline = Pipeline([
        transport.input(),   # mic audio in (VAD/barge-in configured on transport)
        stt,                 # -> TranscriptionFrame
        brain,               # -> TextFrame stream (Claude + bio tools)
        tts,                 # -> audio out (Polly; visemes available for avatar)
        transport.output(),
    ])
    await PipelineRunner().run(PipelineTask(pipeline))


if __name__ == "__main__":
    asyncio.run(main())
