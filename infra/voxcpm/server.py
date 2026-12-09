"""A minimal VoxCPM2 speech server with an OpenAI-style endpoint, for Growth OS narration.

    POST /v1/audio/speech  {"input": "...", "response_format": "wav"}  -> audio/wav
    GET  /health                                                      -> 200 once the model is loaded

Uses the official `voxcpm` package as its README documents:
    VoxCPM.from_pretrained("openbmb/VoxCPM2", load_denoiser=False)
    model.generate(text=..., reference_wav_path=..., cfg_value=2.0, inference_timesteps=10)

ONE NARRATOR. A video is voiced scene by scene, and a voice designed from a text description can
drift between calls. So the server pins the voice: it uses VOXCPM_REFERENCE_WAV if you provide a
clip (voice cloning), otherwise it designs a voice ONCE from VOXCPM_VOICE_PROMPT, saves that
clip, and clones it for every later request.

Every request must carry `Authorization: Bearer $VOXCPM_API_KEY`.
"""
import io
import os
import re
import threading
from pathlib import Path

import numpy as np
import soundfile as sf
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

MODEL_ID = os.getenv("VOXCPM_MODEL", "openbmb/VoxCPM2")
TOKEN = os.getenv("VOXCPM_API_KEY", "")
DATA = Path(os.getenv("VOXCPM_DATA", "/data"))
REFERENCE = Path(os.getenv("VOXCPM_REFERENCE_WAV", str(DATA / "narrator.wav")))
VOICE_PROMPT = os.getenv("VOXCPM_VOICE_PROMPT",
                         "A calm, confident, clear male narrator with a neutral Indian accent")
SEED = int(os.getenv("VOXCPM_SEED", "42"))

app = FastAPI()
_model = None
_lock = threading.Lock()  # one generation at a time: the GPU is the bottleneck anyway


def model():
    global _model
    if _model is None:
        from voxcpm import VoxCPM

        _model = VoxCPM.from_pretrained(MODEL_ID, load_denoiser=False)
    return _model


@app.on_event("startup")
def _load():
    if not TOKEN:
        raise RuntimeError("Set VOXCPM_API_KEY.")
    model()


class Speech(BaseModel):
    input: str
    model: str | None = None
    voice: str | None = None
    response_format: str = "wav"


def _reference() -> Path:
    """The pinned narrator clip, designed once if none was supplied."""
    if REFERENCE.is_file():
        return REFERENCE
    REFERENCE.parent.mkdir(parents=True, exist_ok=True)
    wav = model().generate(
        text=f"({VOICE_PROMPT})Welcome. In this video we walk through one idea, step by step, "
             f"and keep it practical.",
        cfg_value=2.0, inference_timesteps=10, seed=SEED)
    sf.write(REFERENCE, wav, model().tts_model.sample_rate)
    return REFERENCE


@app.get("/health")
def health():
    return {"ok": _model is not None, "model": MODEL_ID}


@app.post("/v1/audio/speech")
def speech(body: Speech, authorization: str = Header(default="")):
    if not TOKEN or authorization != f"Bearer {TOKEN}":
        raise HTTPException(401, "bad token")
    text = body.input.strip()
    if not text or len(text) > 5000:
        raise HTTPException(400, "input must be 1-5000 characters")
    # A leading "(description)" is VoxCPM's voice-design syntax; the pinned clip replaces it.
    text = re.sub(r"^\([^)]{0,300}\)", "", text).strip()
    with _lock:
        ref = str(_reference())
        wav = model().generate(text=text, reference_wav_path=ref, cfg_value=2.0,
                               inference_timesteps=10, seed=SEED)
    buf = io.BytesIO()
    sf.write(buf, np.asarray(wav), model().tts_model.sample_rate, format="WAV")
    return Response(buf.getvalue(), media_type="audio/wav")
