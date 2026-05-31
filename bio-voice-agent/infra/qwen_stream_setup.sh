#!/usr/bin/env bash
# Set up + run the FAST cloned-voice server on the GPU box using the
# dffdeeq Qwen3-TTS-streaming fork. This is the "gapless" path: the fork's
# enable_streaming_optimizations() compiles the decoder/talker/codebook and
# bypasses HF generate() overhead, taking synthesis from ~2x realtime (the
# stock infra/qwen_setup.sh path) to RTF < 1 on an L40S (g6e.xlarge).
#
# Pairs with infra/qwen_tts_server.py (which already calls
# enable_streaming_optimizations when QWEN_STREAM_OPT=1, the default) and the
# agent's QwenTTS backend (TTS_BACKEND=qwen, QWEN_TTS_URL=...). If this server
# is down/unreachable the agent falls back to Polly automatically.
#
# Why a separate script from qwen_setup.sh:
#   - the fork needs Python 3.12 (+ python3.12-dev — torch inductor needs
#     Python.h to JIT-compile kernels) and torch 2.9.1+cu130 in its OWN venv;
#   - it's installed editable from a git clone (module name: qwen_tts), so it
#     SHADOWS upstream `qwen-tts` — keep it isolated in ~/qwen-stream-venv.
#
# ── First, from your laptop ────────────────────────────────────────────────────
#   ./infra/launch_instance.sh Hackathon-127696279288 g6e.xlarge
#   # SSH in via EICE (see /hackathon-aws), then copy the reference clip + this
#   # script + the server up (or pull the deploy bundle from S3):
#   scp infra/qwen_stream_setup.sh infra/qwen_tts_server.py \
#       agent/voice_prompt.wav  ubuntu@<box>:~/
#
# ── On the box (detach, or the compile warmup dies when your SSH drops) ─────────
#   nohup bash ~/qwen_stream_setup.sh > ~/qwen.log 2>&1 & disown
#   tail -f ~/qwen.log          # watch for "[qwen] ready." (first warmup is slow)
#
# ── Back on the agent host ──────────────────────────────────────────────────────
#   ssh -L 8800:localhost:8800 ubuntu@<box>      # (via the EICE ProxyCommand)
#   TTS_BACKEND=qwen QWEN_TTS_URL=http://localhost:8800 QWEN_TTS_TIMEOUT=60 \
#     FILLER_ENABLED=0  <relaunch agent/server.py on :8000>
set -euo pipefail

# --- knobs (env-overridable) --------------------------------------------------
VENV="${QWEN_VENV:-$HOME/qwen-stream-venv}"
FORK_REPO="${QWEN_FORK_REPO:-https://github.com/dffdeeq/Qwen3-TTS-streaming.git}"
FORK_DIR="${QWEN_FORK_DIR:-$HOME/Qwen3-TTS-streaming}"
TORCH_VER="${QWEN_TORCH_VER:-2.9.1}"           # pinned: the flash-attn wheel below matches torch2.9
CUDA_TAG="${QWEN_CUDA_TAG:-cu130}"             # box DLAMI ships CUDA 13.x drivers
# Prebuilt flash-attn wheel (mjun0812) matching cu130 / torch2.9 / cp312. Best-effort:
# memory says flash-attn does NOT speed up Qwen's autoregressive decode (the compile
# does), and the server falls back to sdpa if this is missing — so a 404 here is fine.
FLASH_WHEEL="${QWEN_FLASH_WHEEL:-https://github.com/mjun0812/flash-attention-prebuild-wheels/releases/download/v0.6.8/flash_attn-2.8.3+cu130torch2.9-cp312-cp312-linux_x86_64.whl}"

export QWEN_REF_AUDIO="${QWEN_REF_AUDIO:-$HOME/voice_prompt.wav}"
# Transcript of the reference clip — zero-shot ICL cloning 500s without it. REFINE
# this to match voice_prompt.wav exactly for best fidelity (you know the lecture).
export QWEN_REF_TEXT="${QWEN_REF_TEXT:-The application virus lesson, the first thing that you see}"
export QWEN_MODEL="${QWEN_MODEL:-Qwen/Qwen3-TTS-12Hz-1.7B-Base}"
export QWEN_LANG="${QWEN_LANG:-English}"
export QWEN_STREAM_OPT="${QWEN_STREAM_OPT:-1}"   # the whole point of this script
export QWEN_ATTN="${QWEN_ATTN:-flash_attention_2}"   # server auto-falls back to sdpa
export PORT="${PORT:-8800}"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SERVER="${QWEN_SERVER:-$SCRIPT_DIR/qwen_tts_server.py}"

# --- preflight ----------------------------------------------------------------
[ -f "$QWEN_REF_AUDIO" ] || { echo "Reference clip not found at $QWEN_REF_AUDIO — scp voice_prompt.wav up first."; exit 1; }
[ -f "$SERVER" ]         || { echo "Server not found at $SERVER — scp qwen_tts_server.py up (or set QWEN_SERVER)."; exit 1; }
nvidia-smi -L            || { echo "No GPU visible — are you on the g6e/g5 box?"; exit 1; }

# --- system deps: Python 3.12 (+ dev headers for inductor) + sox --------------
if ! command -v python3.12 >/dev/null 2>&1; then
  echo "==> Installing Python 3.12 (deadsnakes) + dev headers + sox"
  sudo add-apt-repository -y ppa:deadsnakes/ppa
  sudo apt-get update -y
fi
# python3.12-dev is REQUIRED: torch inductor JIT-compiles kernels and needs Python.h.
sudo apt-get install -y python3.12 python3.12-venv python3.12-dev sox

# --- isolated venv ------------------------------------------------------------
echo "==> Creating venv $VENV (python3.12)"
python3.12 -m venv "$VENV"
PIP="$VENV/bin/pip"; PY="$VENV/bin/python"
"$PIP" install -U pip wheel

# --- the streaming fork (editable; provides module `qwen_tts`) ----------------
echo "==> Cloning + installing $FORK_REPO (editable)"
[ -d "$FORK_DIR/.git" ] || git clone "$FORK_REPO" "$FORK_DIR"
"$PIP" install -e "$FORK_DIR"

# --- pin torch to match the prebuilt flash-attn wheel + cu130 -----------------
# (do this AFTER the editable install so the fork's looser pins don't override it)
echo "==> Pinning torch==$TORCH_VER ($CUDA_TAG)"
"$PIP" install --force-reinstall "torch==$TORCH_VER" "torchaudio==$TORCH_VER" \
  --index-url "https://download.pytorch.org/whl/$CUDA_TAG"

# --- server runtime deps ------------------------------------------------------
"$PIP" install -U soundfile fastapi "uvicorn[standard]" pydantic

# --- flash-attn (best-effort; sdpa fallback if it fails) ----------------------
echo "==> flash-attn (optional — server uses sdpa if this is skipped)"
"$PIP" install "$FLASH_WHEEL" 2>/dev/null \
  || { echo "   flash-attn wheel unavailable/mismatched — continuing on sdpa."; export QWEN_ATTN=sdpa; }

# --- run ----------------------------------------------------------------------
echo "==> Starting streaming clone server on :$PORT"
echo "    model=$QWEN_MODEL stream_opt=$QWEN_STREAM_OPT attn=$QWEN_ATTN"
echo "    (first run downloads weights + a max-autotune compile warmup — several min)"
exec "$PY" "$SERVER"
