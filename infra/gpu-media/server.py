"""Self-hosted GPU media server for Growth OS: voice, video footage and images, open models only.

    POST /v1/audio/speech          {"input": "..."}                      -> audio/wav   (VoxCPM2)
    POST /v1/video/generations     {"prompt", "width", "height", "num_frames", "steps",
                                    "negative_prompt", "image_b64"?}     -> video/mp4   (Wan2.2-TI2V-5B)
    POST /v1/images/generations    {"prompt", "width", "height"}        -> image/png   (FLUX.1-schnell)
    GET  /health                                                         -> 200

ONE MODEL AT A TIME. A request for a different model unloads the current one first, and a lock
serialises every request: the GPU never holds two models, never runs two jobs, and so fits a
single 24-48 GB card. The Growth OS pipeline voices all scenes before it renders any, so a video
swaps models once (voice -> video), not per scene.

ONE NARRATOR. The voice is pinned: VOXCPM_REFERENCE_WAV if you supply a clip (with the speaker's
consent), otherwise a voice designed once from VOXCPM_VOICE_PROMPT, saved, and cloned for every
later request.

Every request must carry `Authorization: Bearer $GPU_MEDIA_API_KEY`.
"""
import base64
import gc
import io
import os
import re
import tempfile
import threading
from pathlib import Path

import numpy as np
import soundfile as sf
import torch
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

TOKEN = os.getenv("GPU_MEDIA_API_KEY", "")
DATA = Path(os.getenv("GPU_MEDIA_DATA", "/data"))
VOICE_MODEL = os.getenv("VOXCPM_MODEL", "openbmb/VoxCPM2")
VIDEO_MODEL = os.getenv("WAN_MODEL", "Wan-AI/Wan2.2-TI2V-5B-Diffusers")
IMAGE_MODEL = os.getenv("FLUX_MODEL", "black-forest-labs/FLUX.1-schnell")
REFERENCE = Path(os.getenv("VOXCPM_REFERENCE_WAV", str(DATA / "narrator.wav")))
VOICE_PROMPT = os.getenv("VOXCPM_VOICE_PROMPT",
                         "A calm, confident, clear male narrator with a neutral Indian accent")
SEED = int(os.getenv("GPU_MEDIA_SEED", "42"))
#: Keep model weights on the CPU between denoising steps when the card is small (24 GB).
OFFLOAD = os.getenv("GPU_MEDIA_OFFLOAD", "auto")

app = FastAPI()
_lock = threading.Lock()
_loaded: dict = {"name": None, "model": None}


def _vram_gb() -> float:
    return torch.cuda.get_device_properties(0).total_memory / 1e9 if torch.cuda.is_available() else 0


def _offload() -> bool:
    return OFFLOAD == "on" or (OFFLOAD == "auto" and _vram_gb() < 40)


def _use(name: str):
    """The model `name`, loading it after unloading whatever else is resident."""
    if _loaded["name"] == name:
        return _loaded["model"]
    _loaded["model"] = None
    _loaded["name"] = None
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
    if name == "voice":
        from voxcpm import VoxCPM

        model = VoxCPM.from_pretrained(VOICE_MODEL, load_denoiser=False)
    elif name in ("video", "video_i2v"):
        from diffusers import AutoencoderKLWan, WanImageToVideoPipeline, WanPipeline

        vae = AutoencoderKLWan.from_pretrained(VIDEO_MODEL, subfolder="vae",
                                               torch_dtype=torch.float32)
        cls = WanImageToVideoPipeline if name == "video_i2v" else WanPipeline
        model = cls.from_pretrained(VIDEO_MODEL, vae=vae, torch_dtype=torch.bfloat16)
        model.enable_model_cpu_offload() if _offload() else model.to("cuda")
    elif name == "image":
        from diffusers import FluxPipeline

        model = FluxPipeline.from_pretrained(IMAGE_MODEL, torch_dtype=torch.bfloat16)
        model.enable_model_cpu_offload() if _offload() else model.to("cuda")
    else:
        raise HTTPException(400, f"unknown model {name}")
    _loaded.update(name=name, model=model)
    return model


def _auth(authorization: str) -> None:
    if not TOKEN or authorization != f"Bearer {TOKEN}":
        raise HTTPException(401, "bad token")


@app.on_event("startup")
def _check():
    if not TOKEN:
        raise RuntimeError("Set GPU_MEDIA_API_KEY.")


@app.get("/health")
def health():
    return {"ok": True, "loaded": _loaded["name"], "vram_gb": round(_vram_gb(), 1)}


# ---------------------------------------------------------------- voice

class Speech(BaseModel):
    input: str
    model: str | None = None
    voice: str | None = None
    response_format: str = "wav"


def _reference(model) -> Path:
    if REFERENCE.is_file():
        return REFERENCE
    REFERENCE.parent.mkdir(parents=True, exist_ok=True)
    wav = model.generate(text=f"({VOICE_PROMPT})Welcome. In this video we walk through one "
                              f"idea, step by step, and keep it practical.",
                         cfg_value=2.0, inference_timesteps=10, seed=SEED)
    sf.write(REFERENCE, wav, model.tts_model.sample_rate)
    return REFERENCE


@app.post("/v1/audio/speech")
def speech(body: Speech, authorization: str = Header(default="")):
    _auth(authorization)
    text = re.sub(r"^\([^)]{0,300}\)", "", body.input.strip()).strip()
    if not text or len(text) > 5000:
        raise HTTPException(400, "input must be 1-5000 characters")
    with _lock:
        model = _use("voice")
        wav = model.generate(text=text, reference_wav_path=str(_reference(model)),
                             cfg_value=2.0, inference_timesteps=10, seed=SEED)
        buf = io.BytesIO()
        sf.write(buf, np.asarray(wav), model.tts_model.sample_rate, format="WAV")
    return Response(buf.getvalue(), media_type="audio/wav")


# ---------------------------------------------------------------- video

class VideoRequest(BaseModel):
    prompt: str
    width: int = 1280
    height: int = 704
    num_frames: int = 121
    steps: int = 30
    guidance: float = 5.0
    negative_prompt: str = ""
    image_b64: str | None = None


@app.post("/v1/video/generations")
def video(body: VideoRequest, authorization: str = Header(default="")):
    _auth(authorization)
    if (body.width, body.height) not in ((1280, 704), (704, 1280)):
        raise HTTPException(400, "Wan2.2-TI2V-5B renders 1280x704 or 704x1280")
    frames = max(17, min(121, body.num_frames)) // 4 * 4 + 1
    from diffusers.utils import export_to_video

    with _lock:
        generator = torch.Generator("cpu").manual_seed(SEED)
        args = dict(prompt=body.prompt[:1000], negative_prompt=body.negative_prompt[:500],
                    height=body.height, width=body.width, num_frames=frames,
                    guidance_scale=body.guidance, num_inference_steps=max(10, min(50, body.steps)),
                    generator=generator)
        if body.image_b64:
            from PIL import Image

            pipe = _use("video_i2v")
            image = Image.open(io.BytesIO(base64.b64decode(body.image_b64))).convert("RGB")
            args["image"] = image.resize((body.width, body.height))
        else:
            pipe = _use("video")
        result = pipe(**args).frames[0]
        with tempfile.NamedTemporaryFile(suffix=".mp4") as tmp:
            export_to_video(result, tmp.name, fps=24)
            data = Path(tmp.name).read_bytes()
    return Response(data, media_type="video/mp4")


# ---------------------------------------------------------------- images

class ImageRequest(BaseModel):
    prompt: str
    width: int = 1344
    height: int = 768


@app.post("/v1/images/generations")
def image(body: ImageRequest, authorization: str = Header(default="")):
    _auth(authorization)
    with _lock:
        pipe = _use("image")
        out = pipe(body.prompt[:1000], width=body.width // 16 * 16,
                   height=body.height // 16 * 16, num_inference_steps=4, guidance_scale=0.0,
                   generator=torch.Generator("cpu").manual_seed(SEED)).images[0]
        buf = io.BytesIO()
        out.save(buf, format="PNG")
    return Response(buf.getvalue(), media_type="image/png")
