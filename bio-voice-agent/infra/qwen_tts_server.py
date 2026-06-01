"""Qwen3-TTS voice-cloning server — runs ON THE GPU BOX (g6e/g5), not locally.

Loads Qwen3-TTS once, clones the voice in a reference clip, and exposes the tiny
HTTP contract the agent's QwenTTS backend speaks:

    POST /synthesize   {"text": "..."}     -> audio/wav bytes (cloned voice)
    GET  /health       -> {"status": "ok", "model": "...", "ready": true}

Open weights, no API key. The agent server points QWEN_TTS_URL at this server
(e.g. via an SSH tunnel: ssh -L 8800:localhost:8800 <box>, then
QWEN_TTS_URL=http://localhost:8800). If this server is down/unreachable, the
agent automatically falls back to Polly (see agent/tts.py FallbackTTS).

Setup + run on the box: see infra/qwen_setup.sh.

Env:
  QWEN_MODEL      HF checkpoint (default Qwen/Qwen3-TTS-12Hz-1.7B-Base)
  QWEN_REF_AUDIO  path to the reference clip on the box (the voice to clone)
  QWEN_REF_TEXT   exact transcript of that clip (zero-shot cloning needs it)
  QWEN_LANG       language name (default English)
  QWEN_ATTN       attn impl: flash_attention_2 (default) | sdpa | eager
  PORT            default 8800

Verify on the box after first run:
  curl -sX POST localhost:8800/synthesize -H 'content-type: application/json' \
       -d '{"text":"Hello from the cloned voice."}' --output /tmp/clone.wav
"""

from __future__ import annotations

import io
import os

import soundfile as sf
import torch
import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
from qwen_tts import Qwen3TTSModel

MODEL = os.environ.get("QWEN_MODEL", "Qwen/Qwen3-TTS-12Hz-1.7B-Base")
REF_AUDIO = os.environ.get("QWEN_REF_AUDIO", "voice_prompt.wav")
REF_TEXT = os.environ.get("QWEN_REF_TEXT", "")
LANG = os.environ.get("QWEN_LANG", "English")
ATTN = os.environ.get("QWEN_ATTN", "flash_attention_2")
COMPILE = os.environ.get("QWEN_COMPILE", "0") != "0"  # legacy naive torch.compile (no gain)
XVECTOR = os.environ.get("QWEN_XVECTOR", "0") == "1"  # x-vector-only: faster, lower fidelity
STREAM_OPT = os.environ.get("QWEN_STREAM_OPT", "1") != "0"  # dffdeeq fork: ~6x via compiled decoder/talker/codebook + no HF generate() overhead
# torch.compile mode for the streaming opt. Default drops inductor CUDA-graphs:
# cudagraphs + the varying clause lengths of real narration triggers a device-side
# assert ("probability tensor contains inf/nan" / "ptrs not allocated in pool")
# that POISONS the CUDA context so every later /synthesize 500s. Autotuned kernels
# (the actual speedup) are kept; only the fragile graph capture is dropped.
STREAM_COMPILE_MODE = os.environ.get("QWEN_COMPILE_MODE", "max-autotune-no-cudagraphs")


def _maybe_compile(model):
    """Qwen3-TTS decodes audio autoregressively; the cost is per-step kernel
    launches, not attention. torch.compile (CUDA graphs / reduced overhead) on
    the inner transformer the decode loop calls can cut that. We don't know the
    exact attribute name, so try the common ones and fall back gracefully."""
    if not COMPILE:
        return model
    done = False
    for attr in ("model", "language_model", "llm", "transformer", "lm", "backbone"):
        sub = getattr(model, attr, None)
        if sub is not None and hasattr(sub, "forward"):
            try:
                setattr(model, attr, torch.compile(sub, mode="reduce-overhead"))
                print(f"[qwen] torch.compile -> model.{attr}")
                done = True
            except Exception as exc:  # noqa: BLE001
                print(f"[qwen] compile model.{attr} failed: {exc!r}")
    if not done:
        try:
            model = torch.compile(model, mode="reduce-overhead")
            print("[qwen] torch.compile -> top model")
        except Exception as exc:  # noqa: BLE001
            print(f"[qwen] torch.compile skipped: {exc!r}")
    return model

app = FastAPI(title="qwen3-tts-clone")
_model = None
_prompt = None   # precomputed voice-clone prompt (speaker features) — reused every call


def _load():
    """Load Qwen3-TTS, falling back to sdpa attention if flash-attn is missing."""
    for attn in (ATTN, "sdpa", "eager"):
        try:
            return Qwen3TTSModel.from_pretrained(
                MODEL, device_map="cuda:0", dtype=torch.bfloat16,
                attn_implementation=attn)
        except Exception as exc:  # noqa: BLE001
            print(f"[qwen] load with attn={attn} failed: {exc!r}")
    raise RuntimeError("could not load Qwen3-TTS model")


@app.on_event("startup")
def startup():
    global _model, _prompt
    if not os.path.exists(REF_AUDIO):
        raise RuntimeError(f"QWEN_REF_AUDIO not found: {REF_AUDIO}")
    if not REF_TEXT and not XVECTOR:
        print("[qwen] WARNING: QWEN_REF_TEXT is empty — set it, or use QWEN_XVECTOR=1.")
    print(f"[qwen] loading {MODEL} …")
    _model = _load()

    # Fast path (dffdeeq Qwen3-TTS-streaming fork): compiles decoder/talker/
    # codebook predictor and bypasses HF generate() overhead (~6x). The standard
    # generate_voice_clone() below then just runs faster. Guarded so this server
    # also works on upstream qwen-tts (where the method doesn't exist).
    if STREAM_OPT and hasattr(_model, "enable_streaming_optimizations"):
        try:
            # Belt-and-suspenders: also disable inductor CUDA-graphs globally, since
            # max-autotune can re-enable them regardless of the mode string.
            try:
                import torch._inductor.config as _ic
                _ic.triton.cudagraphs = False
            except Exception:  # noqa: BLE001
                pass
            # Real narration feeds varying clause LENGTHS, so dynamo recompiles the
            # talker/decoder per length and hits recompile_limit (default 8) — each
            # max-autotune recompile costs many seconds, so /synthesize stalls for
            # minutes (GPU near-idle: it's CPU-side recompiling, not generating).
            # Raise the ceiling so automatic-dynamic-shapes (kicks in after a dim
            # recompiles ~twice) has room to generalize to ONE shape-agnostic graph;
            # QWEN_DYNAMO_FORCE_DYNAMIC=1 forces dynamic from the first compile.
            try:
                import torch._dynamo as _td
                _td.config.recompile_limit = int(os.environ.get("QWEN_RECOMPILE_LIMIT", "128"))
                if hasattr(_td.config, "cache_size_limit"):
                    _td.config.cache_size_limit = _td.config.recompile_limit
                if os.environ.get("QWEN_DYNAMO_FORCE_DYNAMIC", "0") == "1":
                    _td.config.assume_static_by_default = False
                    _td.config.automatic_dynamic_shapes = True
                print(f"[qwen] dynamo recompile_limit={_td.config.recompile_limit}, "
                      f"force_dynamic={os.environ.get('QWEN_DYNAMO_FORCE_DYNAMIC', '0')}")
            except Exception as exc:  # noqa: BLE001
                print(f"[qwen] dynamo shape-config skipped: {exc!r}")
            print(f"[qwen] enabling streaming optimizations (compile_mode={STREAM_COMPILE_MODE}; "
                  "first warmup is slow) …")
            _model.enable_streaming_optimizations(
                decode_window_frames=300, use_compile=True, use_cuda_graphs=False,
                compile_mode=STREAM_COMPILE_MODE, use_fast_codebook=True,
                compile_codebook_predictor=True, compile_talker=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[qwen] enable_streaming_optimizations failed: {exc!r}")
    elif COMPILE:
        _model = _maybe_compile(_model)

    # Precompute the speaker prompt ONCE (extracts reference features). Reusing it
    # per call skips re-encoding the reference audio every synth — the main speedup.
    print(f"[qwen] precomputing voice-clone prompt (x_vector_only={XVECTOR}) …")
    _prompt = _model.create_voice_clone_prompt(
        ref_audio=REF_AUDIO, ref_text=(REF_TEXT or None), x_vector_only_mode=XVECTOR)

    try:  # warm up the generation path with the precomputed prompt
        import time as _t
        _t0 = _t.time()
        _model.generate_voice_clone(text=["Warming up."], language=[LANG],
                                    voice_clone_prompt=_prompt)
        print(f"[qwen] warmup done in {_t.time() - _t0:.1f}s.")
    except Exception as exc:  # noqa: BLE001
        print(f"[qwen] warmup failed (continuing): {exc!r}")
    print("[qwen] ready.")


@app.get("/health")
def health():
    return JSONResponse({"status": "ok", "model": MODEL, "ready": _model is not None})


class Req(BaseModel):
    text: str


@app.post("/synthesize")
def synthesize(req: Req):
    if _model is None or _prompt is None:
        return JSONResponse({"error": "model not loaded"}, status_code=503)
    # Reuse the precomputed speaker prompt — no per-call reference re-encoding.
    wavs, sr = _model.generate_voice_clone(
        text=[req.text], language=[LANG], voice_clone_prompt=_prompt)
    buf = io.BytesIO()
    sf.write(buf, wavs[0], sr, format="WAV", subtype="PCM_16")
    return Response(content=buf.getvalue(), media_type="audio/wav")


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8800")))
