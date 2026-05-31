#!/usr/bin/env bash
# Set up + run the Qwen3-TTS voice-cloning server ON THE GPU BOX (g6e/g5).
# Open weights, no API key. Pairs with infra/qwen_tts_server.py and the agent's
# QwenTTS backend (TTS_BACKEND=qwen, QWEN_TTS_URL=...). If this server is down,
# the agent falls back to Polly automatically — cloning is purely additive.
#
# NOTE: this is the STOCK upstream path — simple, but synthesis runs ~2x realtime
# (~8-12s/clause) on an L40S. For the GAPLESS (RTF<1) cloned voice, use
# infra/qwen_stream_setup.sh instead (the dffdeeq Qwen3-TTS-streaming fork).
#
# ── First, launch the box (billable; from your laptop) ─────────────────────────
#   ./infra/launch_instance.sh <your-aws-profile> g6e.xlarge
#   # then SSH in via EICE (see /hackathon-aws), and copy the reference clip up:
#   scp bio-voice-agent/agent/voice_prompt.wav  ubuntu@<box>:~/voice_prompt.wav
#
# ── On the box ─────────────────────────────────────────────────────────────────
#   bash qwen_setup.sh          # installs deps + starts the server on :8800
#
# ── Back on the agent host ─────────────────────────────────────────────────────
#   ssh -L 8800:localhost:8800 ubuntu@<box>        # tunnel the port
#   export TTS_BACKEND=qwen QWEN_TTS_URL=http://localhost:8800
#   # restart agent/server.py — replies now speak in the cloned voice
set -euo pipefail

REF_AUDIO="${QWEN_REF_AUDIO:-$HOME/voice_prompt.wav}"
# Transcript of the reference clip (auto-transcribed; REFINE for best fidelity —
# you know the lecture). Zero-shot cloning is sharper when this matches the clip.
REF_TEXT="${QWEN_REF_TEXT:-The application virus lesson, the first thing that you see}"
PORT="${PORT:-8800}"

[ -f "$REF_AUDIO" ] || { echo "Reference clip not found at $REF_AUDIO — scp voice_prompt.wav up first."; exit 1; }
nvidia-smi -L || { echo "No GPU visible — are you on the g6e/g5 box?"; exit 1; }

echo "==> Python venv + Qwen3-TTS deps"
python3 -m venv ~/qwen-tts-venv
# shellcheck disable=SC1090
source ~/qwen-tts-venv/bin/activate
pip install -U pip
pip install -U qwen-tts soundfile fastapi "uvicorn[standard]"
# flash-attn is optional (needs a CUDA toolchain); the server falls back to sdpa.
pip install -U flash-attn --no-build-isolation || echo "   (flash-attn skipped; server will use sdpa)"

echo "==> Starting Qwen3-TTS clone server on :$PORT (first run downloads ~weights)"
export QWEN_REF_AUDIO="$REF_AUDIO" QWEN_REF_TEXT="$REF_TEXT" PORT="$PORT"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
exec python "$SCRIPT_DIR/qwen_tts_server.py"
