"""Prove the Bedrock brain: streaming text deltas + structural-biology tool-use.

    uv run --with boto3 bio-voice-agent/agent/smoke_test.py --profile <profile>
"""

import argparse
import sys

from bedrock_llm import BedrockBrain


def run(brain: BedrockBrain, prompt: str) -> None:
    print(f"\n\033[1m>>> {prompt}\033[0m")
    for ev in brain.stream(prompt):
        if ev.type == "text":
            sys.stdout.write(ev.text)
            sys.stdout.flush()
        elif ev.type == "tool":
            print(f"\n  \033[33m[tool] {ev.name}({ev.args})\033[0m")
        elif ev.type == "tool_result":
            preview = ev.result[:160].replace("\n", " ")
            print(f"  \033[36m[result] {preview}...\033[0m")
        elif ev.type == "done":
            print()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", default="Hackathon-127696279288")
    ap.add_argument("--region", default="us-west-2")
    args = ap.parse_args()

    brain = BedrockBrain(profile=args.profile, region=args.region)
    # 1) tool-use round-trip (RCSB), 2) a follow-up using conversation memory.
    run(brain, "In one sentence, what is PDB structure 1UBQ and its resolution?")
    run(brain, "And what method was used to determine it?")
    print("\n\033[32mSmoke test complete.\033[0m")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
