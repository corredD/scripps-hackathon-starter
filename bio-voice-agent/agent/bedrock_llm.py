"""Bedrock Claude brain using the Converse streaming API with tool-use.

We hand-roll ConverseStream rather than relying on a framework's LLM service so
we keep full control over three things the voice agent needs together:
streaming text deltas (to feed TTS sentence-by-sentence), tool-use (the
structural-biology lookups), and image content blocks (the vision channel).

Usage:
    brain = BedrockBrain(profile="Hackathon-127696279288")
    for ev in brain.stream(user_text="summarize PDB 1UBQ"):
        if ev.type == "text":  print(ev.text, end="")
        if ev.type == "tool":  log(ev.name, ev.args)

`messages` is kept on the instance so it is a multi-turn conversation. Pass
`image_bytes`/`image_format` to attach an image to the next user turn.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

import boto3

from bio_tools import TOOL_SPECS, dispatch
from system_prompt import SYSTEM_PROMPT

# Low latency matters more than raw power for a real-time voice loop; Sonnet 4.6
# is a good default. Swap to an Opus profile for harder reasoning if needed.
DEFAULT_MODEL = "us.anthropic.claude-sonnet-4-6"


@dataclass
class Event:
    type: str          # "text" | "tool" | "tool_result" | "done"
    text: str = ""
    name: str = ""
    args: dict | None = None
    result: str = ""


class BedrockBrain:
    def __init__(self, profile: str | None = None, region: str = "us-west-2",
                 model_id: str = DEFAULT_MODEL):
        session = boto3.Session(profile_name=profile, region_name=region)
        self.client = session.client("bedrock-runtime")
        self.model_id = model_id
        self.messages: list[dict] = []

    def add_user_turn(self, text: str, image_bytes: bytes | None = None,
                      image_format: str = "png") -> None:
        content: list[dict] = []
        if image_bytes:
            content.append({"image": {"format": image_format,
                                      "source": {"bytes": image_bytes}}})
        content.append({"text": text})
        self.messages.append({"role": "user", "content": content})

    def stream(self, user_text: str | None = None, image_bytes: bytes | None = None,
               image_format: str = "png", max_tool_rounds: int = 4):
        """Yield Events for one user turn, resolving tool calls inline."""
        if user_text is not None:
            self.add_user_turn(user_text, image_bytes, image_format)

        for _ in range(max_tool_rounds):
            assistant_content, tool_uses = yield from self._one_stream()
            self.messages.append({"role": "assistant", "content": assistant_content})

            if not tool_uses:
                yield Event("done")
                return

            tool_result_blocks = []
            for tu in tool_uses:
                yield Event("tool", name=tu["name"], args=tu["input"])
                result = dispatch(tu["name"], tu["input"])
                yield Event("tool_result", name=tu["name"], result=result)
                tool_result_blocks.append({"toolResult": {
                    "toolUseId": tu["toolUseId"],
                    "content": [{"text": result}],
                }})
            self.messages.append({"role": "user", "content": tool_result_blocks})

        yield Event("done")

    def _one_stream(self):
        """Run one ConverseStream call; yield text Events, return (content, tools)."""
        resp = self.client.converse_stream(
            modelId=self.model_id,
            system=[{"text": SYSTEM_PROMPT}],
            messages=self.messages,
            toolConfig={"tools": TOOL_SPECS},
            inferenceConfig={"maxTokens": 1024, "temperature": 0.2},
        )

        text_buf = ""
        cur_tool = None          # {"toolUseId","name","_json"}
        tool_uses = []
        assistant_content = []

        for event in resp["stream"]:
            if "contentBlockStart" in event:
                start = event["contentBlockStart"]["start"]
                if "toolUse" in start:
                    cur_tool = {"toolUseId": start["toolUse"]["toolUseId"],
                                "name": start["toolUse"]["name"], "_json": ""}
            elif "contentBlockDelta" in event:
                delta = event["contentBlockDelta"]["delta"]
                if "text" in delta:
                    text_buf += delta["text"]
                    yield Event("text", text=delta["text"])
                elif "toolUse" in delta and cur_tool is not None:
                    cur_tool["_json"] += delta["toolUse"].get("input", "")
            elif "contentBlockStop" in event:
                if cur_tool is not None:
                    args = json.loads(cur_tool["_json"] or "{}")
                    tool_uses.append({"toolUseId": cur_tool["toolUseId"],
                                      "name": cur_tool["name"], "input": args})
                    assistant_content.append({"toolUse": {
                        "toolUseId": cur_tool["toolUseId"],
                        "name": cur_tool["name"], "input": args}})
                    cur_tool = None
                elif text_buf:
                    assistant_content.append({"text": text_buf})
                    text_buf = ""

        if text_buf:  # no explicit stop for the trailing text block
            assistant_content.append({"text": text_buf})
        return assistant_content, tool_uses
